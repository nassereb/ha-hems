"""Translate household controls into battery authority and readable status.

Persists the household choices and resumes both controllers when ready.
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError

from ..const import AUTOMATIC_MANAGEMENT, CAPACITY_PROTECTION, OFF_PEAK_TOP_UP
from ..models.battery import IDLE_W, Strategy, WorkMode
from ..planning.live_battery import TOP_UP_PENDING
from ..settings import BatteryPolicy

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .. import HemsConfigEntry
    from ..models.battery import Proposal
    from ..models.state import HemsState
    from ..telemetry.marstek import MarstekTelemetry
    from .executor import NativeExecutor
    from .live import LiveControlPipeline
    from .top_up import OffPeakTopUp


class BatteryControlManager:
    """Handle enable, stop, acknowledgement and status requests from HA entities.

    Saves household choices and delegates individual writes to the executor.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HemsConfigEntry,
        *,
        telemetry: MarstekTelemetry,
        native: NativeExecutor,
        live: LiveControlPipeline,
        top_up: OffPeakTopUp,
        refresh: Callable[[], None],
        state: Callable[[], HemsState | None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._telemetry = telemetry
        self._native = native
        self._live = live
        self._top_up = top_up
        self._refresh = refresh
        self._state = state
        # Restore operator intent only. Fresh observations must pass normal checks.
        self._resume_top_up = entry.options.get(OFF_PEAK_TOP_UP, False) is True

    def _save_enabled(self, key: str, enabled: bool) -> None:
        if self._entry.options.get(key) is enabled:
            return
        self._hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, key: enabled}
        )

    @property
    def automatic_enabled(self) -> bool:
        return self._entry.options.get(AUTOMATIC_MANAGEMENT, False) is True

    @property
    def top_up_enabled(self) -> bool:
        return self._resume_top_up or self._top_up.enabled

    def set_top_up(self, enabled: bool) -> None:
        if enabled:
            self._top_up.enable()
        else:
            self._top_up.disable()
        self._resume_top_up = False
        self._save_enabled(OFF_PEAK_TOP_UP, enabled)
        self._refresh()

    def resume_saved_controls(self) -> None:
        """Keep ready batteries managed while the household control is enabled."""
        if self.automatic_enabled and not self._native.busy:
            try:
                self.start_automatic()
            except HomeAssistantError:
                pass  # The next observation retries without bypassing arming checks.
        if self._resume_top_up:
            try:
                self._top_up.enable(restoring=True)
            except HomeAssistantError as err:
                self._top_up.status = f"Waiting to resume: {err}"
            else:
                self._resume_top_up = False

    @property
    def peak_reserve(self) -> int:
        return BatteryPolicy.from_options(self._entry.options).peak_soc_reserve

    @property
    def last_confirmed(self) -> Mapping[str, dict]:
        return self._native.last_confirmed

    @property
    def discharge_request(self) -> Proposal | None:
        return self._native.discharge_request

    async def async_acknowledge(self, key: str) -> None:
        await self._native.async_acknowledge(key)

    def set_discharge_preference(self, key: str, enabled: bool) -> None:
        if key != CAPACITY_PROTECTION:
            raise ValueError("Unknown battery preference")
        self._hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, key: enabled}
        )
        self._refresh()  # Invalidate a queued request before its final safety check.

    def start_automatic(self) -> None:
        """Enable discharge management once a configured battery is ready."""
        failure = None
        for key in self._telemetry.names:
            if key in self._native.armed:
                continue
            try:
                self._native.arm(key)
            except HomeAssistantError as err:
                failure = err
        if not self._native.active:
            raise HomeAssistantError(str(failure or "Configure a Marstek battery in HEMS first"))
        self._save_enabled(AUTOMATIC_MANAGEMENT, True)

    def stop_automatic(self, *, include_top_up: bool = True) -> None:
        """Relinquish discharge authority; Stop HEMS also releases its own top-up."""
        self._save_enabled(AUTOMATIC_MANAGEMENT, False)
        for key in tuple(self._native.armed):
            self._native.disarm(key, reason="user_stopped")
        if include_top_up:
            self.set_top_up(False)
        else:
            self._refresh()

    @property
    def capacity_control_enabled(self) -> bool:
        return self._live.capacity_control_enabled(self._native)

    @property
    def live_battery_strategy(self) -> Strategy | None:
        return self._live.plan.strategy if self._native.active and self._live.plan else None

    @property
    def battery_strategy_state(self) -> str:
        """Report the current controller decision, including top-up ownership."""
        if self._capacity_support_planned:
            return Strategy.CAPACITY.value
        if self._top_up.engaged:
            if self._top_up.status == "Charging":
                return "top_up"
            if not self._top_up.enabled or self._top_up.status == "Releasing RS485 control":
                return "releasing_top_up"
            return "waiting"
        if not self._native.active:
            return "inactive"
        if self._live.plan is None:
            return "waiting"
        return self._live.plan.strategy.value

    @property
    def battery_control_status(self) -> str:
        if self._top_up.engaged and not self._capacity_support_planned:
            return self._top_up.status
        if self._native.needs_reconciliation:
            return "Check battery settings before restarting HEMS"
        if not self._native.active:
            if self.automatic_enabled:
                return "Waiting for a battery in Self Consumption with fresh readings"
            if not self._telemetry.names:
                return "Connect your batteries in HEMS setup"
            return "Monitoring only · automatic management is off"
        if self._native.discharge_request:
            return "Checking a new battery limit"
        if self._live.plan is None:
            return "Waiting for battery readings"
        if TOP_UP_PENDING in self._live.plan.blocked:
            return "Holding ordinary discharge until all batteries reach the top-up target"
        state = self._state()
        if state and self._live.plan.strategy is not Strategy.CAPACITY and any(
            b.mode is not WorkMode.SELF for b in state.fleet if b.mode is not None
        ):
            return "Waiting for all batteries to be in Self Consumption"
        if self._live.plan.strategy is Strategy.PRESERVE:
            return "Saving battery energy · no household demand"
        if self._live.plan.strategy is Strategy.SELF_CONSUMPTION:
            return (
                "Allowing battery discharge to help supply your home"
                if any(t.discharge_w for t in self._live.plan.targets)
                else "Saving battery energy · reserve reached"
            )
        if self._live.plan.strategy is Strategy.CAPACITY:
            fleet = state.fleet if state is not None else ()
            confirmed = [
                unit
                for unit in fleet
                if unit.key in self._native.owned_capacity and (unit.max_discharge_w or 0) > 0
            ]
            if any(unit.ac and unit.ac.value > IDLE_W for unit in confirmed):
                return "Batteries are helping limit quarter-hour import"
            if confirmed:
                return "Peak support cap confirmed · no discharge measured"
            if any(t.discharge_w for t in self._live.plan.targets):
                return "Peak protection · no battery support confirmed"
            return "Peak protection · no eligible battery energy"
        return {
            Strategy.SOLAR: "Leaving solar charging to the batteries",
        }.get(self._live.plan.strategy, "Waiting for reliable meter and battery readings")

    def unit_status(self, key: str) -> str:
        """Explain management authority separately from measured battery operation."""
        status = self._native.status.get(key, "")
        if "reconciliation_required" in status:
            return "Check battery settings before restarting HEMS"
        if status == "waiting_for_readings":
            return "Managed by HEMS · waiting for readings"
        if key in self._native.armed:
            return "Managed by HEMS"
        return "Monitoring only"

    @property
    def _capacity_support_planned(self) -> bool:
        return bool(
            self._native.active and self._live.plan
            and self._live.plan.strategy is Strategy.CAPACITY
            and any(t.discharge_w for t in self._live.plan.targets)
        )

    @property
    def capacity_status(self) -> str:
        if self.capacity_control_enabled:
            if self._top_up.engaged:
                return "Available on other eligible batteries while top-up releases its battery"
            return "Available to help limit quarter-hour import"
        if not self._entry.options.get(CAPACITY_PROTECTION, True):
            return "Off · quarter-hour monitoring continues"
        return "Monitoring only · automatic battery control is inactive"
