"""Apply household battery goals across the configured Marstek fleet."""

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from ..const import (
    AUTOMATIC_MANAGEMENT, OFF_PEAK_TOP_UP, TOP_UP_POWER, TOP_UP_TARGET,
)
from ..models.battery import (
    IDLE_W, Battery, BatteryPlan, Capabilities, DischargeCommand, DischargeGoal,
    FleetPower, FleetSnapshot, Setting, Strategy, WorkMode, available_discharge_power,
)
from ..models.charging import ChargeActivity, ChargePermission
from ..models.state import LiveControlResult
from ..planning.live_battery import TOP_UP_PENDING, allocate_discharge
from ..settings import (
    FLEET_MAX_DISCHARGE, FLEET_MAX_DISCHARGE_SETTING, NUMBERS, DischargeLimits,
    number_value, update_number,
)
from ..telemetry.marstek import MarstekTelemetry, NativeSettingChange
from .executor import MarstekServiceAdapter, NativeExecutor
from .top_up import AWAITING_CHARGE_REQUEST, TopUpController, TopUpFrame

if TYPE_CHECKING:
    from homeassistant.core import Event, EventStateChangedData, HomeAssistant

    from .. import HemsConfigEntry


@dataclass(frozen=True, slots=True)
class FleetObservation:
    """Fleet readings and control results for the current household evaluation."""

    batteries: tuple[Battery, ...]
    live: LiveControlResult
    native_setting_changes: tuple[NativeSettingChange, ...]


class FleetBMS:
    """Own battery selection, allocation, and verified device writes.

    Callers supply aggregate power goals and charging permission.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HemsConfigEntry,
        *,
        recheck_discharge: Callable[[datetime, FleetPower], DischargeGoal],
        changed: Callable[[], None],
        refresh: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._telemetry = MarstekTelemetry(hass, entry.options)
        adapter = MarstekServiceAdapter(hass, self._telemetry)
        self._top_up = TopUpController(
            hass, self._telemetry, adapter, changed,
            charge_w=number_value(entry.options, TOP_UP_POWER),
            target_soc=number_value(entry.options, TOP_UP_TARGET),
        )
        self._native = NativeExecutor(hass, adapter, self._read_fleet, self._candidate, changed)
        self._recheck_discharge = recheck_discharge
        self._refresh = refresh
        self._observation: FleetObservation | None = None
        self._last_readbacks: dict[str, Battery] = {}
        self._native_setting_changes: deque[NativeSettingChange] = deque(maxlen=8)
        self._closed = False

    @property
    def entity_ids(self) -> set[str]:
        return self._telemetry.entity_ids

    @property
    def names(self) -> Mapping[str, str]:
        return self._telemetry.names

    @property
    def top_up_status(self) -> str:
        return self._top_up.status

    @property
    def waiting_for_charge_request(self) -> bool:
        return self._top_up.status == AWAITING_CHARGE_REQUEST

    def top_up_attributes(self) -> dict[str, Any]:
        top_up = self._top_up
        return {
            "battery": top_up.battery,
            "target_charge_pct": top_up.target_soc,
            "configured_charge_power_w": top_up.configured_charge_w,
            "active_charge_power_w": top_up.charge_w if top_up.engaged else None,
            "native_target_charge_pct": top_up.native_target_soc,
            "resets_on_restart": False,
        }

    def last_readback(self, key: str) -> Battery | None:
        return self._last_readbacks.get(key)

    def set_number(self, key: str, value: float) -> None:
        """Set a fleet-wide top-up target, charging power, or discharge reserve."""
        options = update_number(self._entry.options, key, value)
        charge_w = NUMBERS[TOP_UP_POWER].validate(number_value(options, TOP_UP_POWER))
        target_soc = NUMBERS[TOP_UP_TARGET].validate(number_value(options, TOP_UP_TARGET))
        if self._hass.config_entries.async_update_entry(self._entry, options=options):
            self._top_up.configure(charge_w, target_soc=target_soc)
            self._refresh()

    def set_max_discharge(self, watts: int) -> None:
        """Set the combined discharge ceiling for automatic management."""
        limit = FLEET_MAX_DISCHARGE_SETTING.validate(watts)
        options = {**self._entry.options, FLEET_MAX_DISCHARGE: limit}
        if self._hass.config_entries.async_update_entry(self._entry, options=options):
            self._refresh()

    def observe(
        self, now: datetime, *,
        discharge: Callable[[FleetPower], DischargeGoal],
        charge: Callable[[ChargeActivity], ChargePermission],
    ) -> FleetObservation:
        """Evaluate both control paths using one set of battery measurements."""
        batteries = self._telemetry.batteries(now)
        for battery in batteries:
            if battery.ac is not None and battery.soc is not None and battery.mode is not None:
                self._last_readbacks[battery.key] = battery
        if not self._closed:
            self._resume_saved_controls()
        frame = self._fleet_snapshot(now, batteries)
        goal = discharge(self._power(frame)) if self._native.active else None
        live = self._observe_discharge(frame, goal)
        busy = self._native.busy
        permission = charge(self._top_up.activity(batteries, available=not busy))
        self._top_up.observe(TopUpFrame(now, batteries, busy, permission))
        self._observation = FleetObservation(
            batteries, live, tuple(self._native_setting_changes),
        )
        return self._observation

    def _observe_discharge(
        self, frame: FleetSnapshot, goal: DischargeGoal | None,
    ) -> LiveControlResult:
        limits = DischargeLimits.from_options(self._entry.options)
        plan = None
        if self._native.active and goal is not None:
            can_schedule = self._native.prepare(frame)
            plan, candidate = self._allocate(frame, goal, limits)
            if can_schedule and candidate is not None:
                self._native.schedule(frame, candidate)
        return LiveControlResult(
            armed=self._native.active,
            plan=plan if self._native.active else None,
            authorized_discharge_w=min(
                sum(limits.unit_limit(key) for key in self._native.armed), limits.site_w,
            ),
        )

    def _fleet_snapshot(self, now: datetime, batteries: tuple[Battery, ...]) -> FleetSnapshot:
        present = {unit.key for unit in batteries}
        missing = tuple(
            Battery(key=key, capabilities=Capabilities())
            for key in self._telemetry.names if key not in present
        )
        return FleetSnapshot(now=now, batteries=batteries + missing)

    def _read_fleet(self, now: datetime) -> FleetSnapshot:
        return self._fleet_snapshot(now, self._telemetry.batteries(now))

    def _power(self, frame: FleetSnapshot) -> FleetPower:
        charging = self._top_up.owned_battery_key
        available = tuple(
            power for unit in frame.batteries if unit.key != charging
            and (power := available_discharge_power(unit, frame.now)) is not None
        )
        return FleetPower(
            tuple(unit.ac for unit in frame.batteries), available, bool(self._native.owned_capacity),
        )

    def _allocate(
        self, frame: FleetSnapshot, goal: DischargeGoal, limits: DischargeLimits,
    ) -> tuple[BatteryPlan, DischargeCommand | None]:
        charging = self._top_up.owned_battery_key
        plan, command = allocate_discharge(
            frame, self._native.armed, limits, goal,
            charging=charging, owned_capacity=self._native.owned_capacity,
        )
        if self._top_up.engaged and (not goal.allow_partial or charging is None):
            return plan, None
        return plan, command

    def _candidate(self, frame: FleetSnapshot) -> DischargeCommand | None:
        goal = self._recheck_discharge(frame.now, self._power(frame))
        limits = DischargeLimits.from_options(self._entry.options)
        return self._allocate(frame, goal, limits)[1]

    def source_changed(self, event: Event[EventStateChangedData]) -> None:
        data = event.data
        change = self._telemetry.setting_change(data["entity_id"], data["old_state"], data["new_state"])
        if change is None:
            return
        if (
            change.setting == Setting.CHARGE_W
            and event.context.user_id is None
            and self._top_up.owns_limit_change(change.battery, change.current)
        ) or (
            change.setting == Setting.MODE
            and self._top_up.owns_mode_change(change.battery, change.current, event.context)
        ) or self._native.observed_change(change, event.context):
            change = replace(change, source="hems_command_observed_not_confirmed")
        self._native_setting_changes.append(change)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._top_up.close()
        self._native.close()

    async def async_close(self) -> None:
        self.close()
        await self._native.async_close()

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
        return self._entry.options.get(OFF_PEAK_TOP_UP, False) is True

    def enable_top_up(self) -> None:
        """Enable scheduled charging toward the configured fleet target."""
        self._top_up.enable()
        self._save_enabled(OFF_PEAK_TOP_UP, True)
        self._refresh()

    def resume_self_consumption(self) -> None:
        """Stop top-up and verify release of any HEMS charging override."""
        self._top_up.disable()
        self._save_enabled(OFF_PEAK_TOP_UP, False)
        self._refresh()

    def _resume_saved_controls(self) -> None:
        """Keep ready batteries managed while the household control is enabled."""
        if self.automatic_enabled and not self._native.busy:
            try:
                self.start_automatic()
            except HomeAssistantError:
                pass  # The next observation retries without bypassing arming checks.
        if self.top_up_enabled and not self._top_up.enabled:
            try:
                self._top_up.enable()
            except HomeAssistantError as err:
                self._top_up.status = f"Waiting to resume: {err}"

    @property
    def discharge_active(self) -> bool:
        return self._native.active

    @property
    def top_up_engaged(self) -> bool:
        return self._top_up.engaged

    @property
    def last_confirmed_w(self) -> Mapping[str, int]:
        return self._native.last_confirmed_w

    @property
    def discharge_request(self) -> DischargeCommand | None:
        return self._native.discharge_request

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
            self._native.disarm(key)
        if include_top_up:
            self.resume_self_consumption()
        else:
            self._refresh()

    @property
    def battery_strategy_state(self) -> str:
        """Report the current controller decision, including top-up ownership."""
        state = self._observation
        plan = state.live.plan if state is not None else None
        if self._top_up.engaged and not self._capacity_support_planned(plan):
            if self._top_up.status == "Charging":
                return "top_up"
            if not self._top_up.enabled or self._top_up.status == "Releasing RS485 control":
                return "releasing_top_up"
            return "waiting"
        if not self._native.active:
            return "inactive"
        return plan.strategy.value if plan is not None else "waiting"

    @property
    def battery_control_status(self) -> str:
        state = self._observation
        plan = state.live.plan if state is not None else None
        if self._top_up.engaged and not self._capacity_support_planned(plan):
            return self._top_up.status
        if self.automatic_enabled and self._native.waiting_for_readbacks:
            return "Waiting for fresh battery readings"
        if not self._native.active:
            if self.automatic_enabled:
                return "Waiting for a battery in Self Consumption with fresh readings"
            if not self._telemetry.names:
                return "Connect your batteries in HEMS setup"
            return "Monitoring only · automatic management is off"
        if self._native.discharge_request:
            return "Checking a new battery limit"
        if state is None or plan is None:
            return "Waiting for battery readings"
        if TOP_UP_PENDING in plan.blocked:
            return "Holding ordinary discharge until all batteries reach the top-up target"
        if plan.strategy is not Strategy.CAPACITY and any(
            b.mode is not WorkMode.SELF for b in state.batteries if b.mode is not None
        ):
            return "Waiting for all batteries to be in Self Consumption"
        if plan.strategy is Strategy.PRESERVE:
            return "Saving battery energy · no household demand"
        if plan.strategy is Strategy.SELF_CONSUMPTION:
            return (
                "Allowing battery discharge to help supply your home"
                if any(t.discharge_w for t in plan.targets)
                else "Saving battery energy · reserve reached"
            )
        if plan.strategy is Strategy.CAPACITY:
            confirmed = [
                unit
                for unit in state.batteries
                if unit.key in self._native.owned_capacity and (unit.max_discharge_w or 0) > 0
            ]
            if any(unit.ac and unit.ac.value > IDLE_W for unit in confirmed):
                return "Batteries are helping limit quarter-hour import"
            if confirmed:
                return "Peak support cap confirmed · no discharge measured"
            if any(t.discharge_w for t in plan.targets):
                return "Peak protection · no battery support confirmed"
            return "Peak protection · no eligible battery energy"
        if plan.strategy is Strategy.SOLAR:
            return "Leaving solar charging to the batteries"
        return "Waiting for reliable meter and battery readings"

    def unit_status(self, key: str) -> str:
        """Explain management authority separately from measured battery operation."""
        if key not in self._native.armed:
            return "Monitoring only"
        state = self._observation
        if state and any(
            b.key == key and (b.ac is None or not b.discharge_ready) for b in state.batteries
        ):
            return "Managed by HEMS · waiting for readings"
        return "Managed by HEMS"

    def _capacity_support_planned(self, plan: BatteryPlan | None) -> bool:
        return (
            self._native.active
            and plan is not None
            and plan.strategy is Strategy.CAPACITY
            and any(t.discharge_w for t in plan.targets)
        )
