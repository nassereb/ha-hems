"""Translate household controls into battery authority and readable status.

Persists on/off preferences, resumes approved controls when ready, and coordinates
permissions with the native executor and the separate top-up controller.
"""

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import (
    AUTOMATIC_MANAGEMENT, CAPACITY_PROTECTION, OFF_PEAK_TOP_UP,
    TOP_UP_POWER, TOP_UP_TARGET,
)
from ..models.battery import IDLE_W, Strategy, WorkMode
from ..settings import BatteryPolicy
from .permissions import NATIVE_PERMITS, Control, Permission

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .. import HemsConfigEntry
    from ..models.battery import Proposal
    from ..models.state import HemsState
    from ..telemetry.marstek import MarstekTelemetry
    from .executor import NativeExecutor
    from .live import LiveControlPipeline
    from .top_up import OffPeakTopUp

_LOGGER = logging.getLogger(__name__)


class BatteryControlManager:
    """Handle enable, stop, acknowledgement and status requests from HA entities.

    Owns saved household intent and per-battery permissions; the executor handles
    individual writes and their confirmation.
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
        permissions: Mapping[str, Permission],
        refresh: Callable[[], None],
        state: Callable[[], HemsState | None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._telemetry = telemetry
        self._native = native
        self._live = live
        self._top_up = top_up
        self.permissions = permissions
        self._refresh = refresh
        self._state = state
        # Restore operator intent only. Fresh observations must pass normal checks.
        self._resume_automatic = entry.options.get(AUTOMATIC_MANAGEMENT, False) is True
        self._resume_top_up = entry.options.get(OFF_PEAK_TOP_UP, False) is True

    def _save_enabled(self, key: str, enabled: bool) -> None:
        if self._entry.options.get(key) is enabled:
            return
        self._hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, key: enabled}
        )

    @property
    def automatic_enabled(self) -> bool:
        return bool(self._entry.options.get(AUTOMATIC_MANAGEMENT, False) or self._resume_automatic)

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
        """Keep approved batteries managed while the household control is enabled."""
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

    @staticmethod
    def load_permissions(
        keys: Iterable[str], options: Mapping[str, Any]
    ) -> dict[str, Permission]:
        permissions = {}
        for key in keys:
            try:
                permissions[key] = Permission.parse(options.get(NATIVE_PERMITS, {}).get(key, {}))
            except TypeError, ValueError, AttributeError:
                _LOGGER.warning("Invalid native commissioning data; battery control disabled")
        return permissions

    @property
    def peak_reserve(self) -> int:
        return BatteryPolicy.from_options(self._entry.options).peak_soc_reserve

    @property
    def armed(self) -> Mapping[str, frozenset[Control]]:
        return self._native.armed

    @property
    def status(self) -> Mapping[str, str]:
        return self._native.status

    @property
    def last_confirmed(self) -> Mapping[str, dict]:
        return self._native.last_confirmed

    @property
    def discharge_request(self) -> Proposal | None:
        return self._native.discharge_request

    def disarm(self, key: str, scope: Control | None = None) -> None:
        self._native.disarm(key, scope)

    async def async_acknowledge(self, key: str) -> None:
        await self._native.async_acknowledge(key)

    def disarm_for_policy_change(self, options: Mapping[str, Any]) -> None:
        if self.automatic_enabled:
            return  # The fresh planner and executor precheck apply the new policy.
        if self._native.active and any(
            options.get(key) != self._entry.options.get(key)
            for key in options.keys() | self._entry.options.keys()
            if key not in {TOP_UP_POWER, TOP_UP_TARGET,
                           AUTOMATIC_MANAGEMENT, OFF_PEAK_TOP_UP}
        ):
            for key in tuple(self._native.armed):
                self._native.disarm(key, reason="policy_changed_disarmed")

    def arm_native(self, key: str, scope: Control) -> None:
        proof = self.permissions.get(key, Permission())
        other = self._native.armed.keys() - {key}
        rotation_scopes = {Control.DISCHARGE, Control.CAPACITY}
        owner_rotation = (
            proof.owner_ordinary_cap
            and scope in rotation_scopes
            and all(
                self.permissions[k].owner_ordinary_cap
                and self._native.armed[k] <= rotation_scopes
                for k in other
            )
        )
        if (
            other
            and not owner_rotation
            and (
                not proof.may_share_p1
                or not all(self.permissions[k].may_share_p1 for k in other)
            )
        ):
            raise HomeAssistantError(
                "Concurrent battery authority requires verified shared P1 for all armed units"
            )
        if (
            scope is Control.RESERVE
            and proof.allows(scope)
            and not (proof.self_discharge and proof.zero_discharge and proof.unit_discharge_w)
        ):
            unit = next(
                (b for b in self._telemetry.batteries(dt_util.utcnow()) if b.key == key),
                None,
            )
            native = unit.capabilities.discharge_soc if unit else None
            required = max(proof.floor_pct, self.peak_reserve)
            if native is None or native.maximum < required:
                raise HomeAssistantError(
                    "The native cutoff cannot cover the configured reserve; "
                    "verify the discharge-stop fallback"
                )
        self._native.arm(key, scope, proof)

    @property
    def discharge_managed(self) -> bool:
        return any(
            scopes & {Control.DISCHARGE, Control.CAPACITY} for scopes in self._native.armed.values()
        )

    def set_discharge_preference(self, key: str, enabled: bool) -> None:
        if key != CAPACITY_PROTECTION:
            raise ValueError("Unknown battery preference")
        self._hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, key: enabled}
        )
        self._refresh()  # Invalidate a queued request before its final safety check.

    def start_automatic(self) -> None:
        """Arm approved cap control only. Never take over a manual unit."""
        eligible = [
            key for key, proof in self.permissions.items() if proof.allows(Control.DISCHARGE)
        ]
        if not eligible:
            raise HomeAssistantError(
                "No battery is approved for automatic discharge. See Batteries."
            )
        if sum(self.permissions[key].may_share_p1 for key in eligible) >= 2:
            eligible.sort(key=lambda key: not self.permissions[key].may_share_p1)
        failure = None
        for key in eligible:
            try:
                if Control.DISCHARGE not in self.armed.get(key, ()):
                    self.arm_native(key, Control.DISCHARGE)
                if (self.permissions[key].allows(Control.CAPACITY)
                        and Control.CAPACITY not in self.armed.get(key, ())):
                    self.arm_native(key, Control.CAPACITY)
            except HomeAssistantError as err:
                # Another approved unit may be available; don't undo one that can already run.
                failure = err
        if not self.discharge_managed:
            raise HomeAssistantError(str(failure or "No approved battery is ready for control"))
        self._resume_automatic = False
        self._save_enabled(AUTOMATIC_MANAGEMENT, True)

    def stop_automatic(self, *, include_top_up: bool = True) -> None:
        """Relinquish discharge authority; Stop HEMS also releases its own top-up."""
        self._resume_automatic = False
        self._save_enabled(AUTOMATIC_MANAGEMENT, False)
        if include_top_up:
            self.set_top_up(False)
        for key in tuple(self._native.armed):
            self._native.disarm(key, reason="user_stopped")
        self._refresh()

    @property
    def owner_discharge_active(self) -> bool:
        return self._live.owner_discharge_active(self._native)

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
        if not self.discharge_managed:
            if self._resume_automatic:
                return "Waiting to resume automatic management after restart"
            if "external_change_disarmed" in self._native.status.values():
                return "Paused after a battery setting changed"
            if not self.permissions:
                return "Connect your batteries in HEMS setup"
            if not any(p.allows(Control.DISCHARGE) for p in self.permissions.values()):
                return "Monitoring only · battery safety checks incomplete"
            return "Monitoring only · automatic management is off"
        if self._native.discharge_request:
            return "Checking a new battery limit"
        if self._live.plan is None:
            return "Waiting for battery readings"
        state = self._state()
        if self._live.plan.strategy is not Strategy.CAPACITY and any(
            b.mode is not WorkMode.SELF for b in state.fleet if b.mode is not None
        ):
            return "Waiting for all batteries to be in Self Consumption"
        if self._live.plan.strategy is Strategy.PRESERVE:
            return "Saving battery energy · no household demand"
        if self._live.plan.strategy is Strategy.SELF_CONSUMPTION:
            return (
                "Allowing battery discharge to help supply your home"
                if any(t.discharge_w for t in self._live.plan.targets)
                else "Saving battery energy · no approved battery above its reserve"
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
        status = self.status.get(key, "")
        scopes = self.armed.get(key, ())
        if status == "waiting_for_readings":
            return "Managed by HEMS · waiting for readings"
        if status == "external_change_disarmed":
            return "Manual override · HEMS paused"
        if "reconciliation_required" in status:
            return "Check battery settings before restarting HEMS"
        if status == "native_telemetry_lost_disarmed":
            return "Readings lost · HEMS paused"
        if {Control.DISCHARGE, Control.CAPACITY}.intersection(scopes):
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
        return "Monitoring only · no approved battery control active"
