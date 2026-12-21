"""Apply household battery goals across the configured Marstek fleet."""

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import (
    AUTOMATIC_MANAGEMENT, BATTERY_MAX_AGE, OFF_PEAK_TOP_UP, TOP_UP_POWER, TOP_UP_TARGET,
)
from ..models.battery import (
    Battery, BatteryPlan, Capabilities, DischargeCommand, DischargeGoal, FleetPower,
    FleetSnapshot, FleetStatus, LiveControlResult, NativeSettingChange, Setting,
    WorkMode, available_discharge_power,
)
from ..models.charging import ChargeActivity, ChargeRequest
from ..settings import (
    FLEET_MAX_DISCHARGE, FLEET_MAX_DISCHARGE_SETTING, NUMBERS, DischargeLimits,
    number_value, update_number,
)
from ..telemetry.marstek import MarstekTelemetry
from .discharge_allocation import allocate_discharge
from .executor import NativeExecutor
from .marstek_adapter import MarstekServiceAdapter
from .top_up import AWAITING_CHARGE_REQUEST, TopUpController, TopUpFrame

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Event, EventStateChangedData, HomeAssistant



@dataclass(frozen=True, slots=True)
class FleetObservation:
    """Fleet readings and control results for the current household evaluation."""

    batteries: tuple[Battery, ...]
    live: LiveControlResult
    native_setting_changes: tuple[NativeSettingChange, ...]


class FleetBMS:
    """Own battery selection, allocation, and verified device writes.

    Callers supply aggregate power goals and time-bounded charge requests.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        recheck_discharge: Callable[[datetime, FleetPower], DischargeGoal],
        changed: Callable[[], None],
        refresh: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._telemetry = MarstekTelemetry(hass, entry.options)
        self._adapter = MarstekServiceAdapter(hass, self._telemetry)
        self._top_up = TopUpController(
            hass, self._telemetry, self._adapter, changed,
            charge_w=number_value(entry.options, TOP_UP_POWER),
            target_soc=number_value(entry.options, TOP_UP_TARGET),
        )
        self._native = NativeExecutor(hass, self._adapter, self._authorize_discharge, self._discharge_finished)
        self._recheck_discharge = recheck_discharge
        self._changed = changed
        self._refresh = refresh
        self._armed: set[str] = set()
        self._owned_support: set[str] = set()
        self._last_confirmed_w: dict[str, int] = {}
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

    def observe_batteries(self, now: datetime) -> FleetSnapshot:
        """Read the fleet and restore enabled controls as batteries become ready."""
        frame = self._read_fleet(now)
        for battery in frame.batteries:
            if battery.ac is not None and battery.soc is not None and battery.mode is not None:
                self._last_readbacks[battery.key] = battery
        if not self._closed:
            self._resume_saved_controls()
        return frame

    def charge_activity(self, frame: FleetSnapshot) -> ChargeActivity:
        return self._top_up.activity(frame.batteries, available=not self._native.busy)

    def apply_charge(self, frame: FleetSnapshot, request: ChargeRequest | None) -> None:
        busy = self._native.busy
        self._top_up.observe(TopUpFrame(frame.now, frame.batteries, busy, request))

    def record(self, frame: FleetSnapshot, live: LiveControlResult) -> FleetObservation:
        self._observation = FleetObservation(
            frame.batteries, live, tuple(self._native_setting_changes),
        )
        return self._observation

    def apply_discharge(
        self, frame: FleetSnapshot, goal: DischargeGoal | None,
    ) -> LiveControlResult:
        limits = DischargeLimits.from_options(self._entry.options)
        plan = None
        if self.discharge_active and goal is not None:
            can_schedule = not self._closed and not self._native.busy
            if can_schedule:
                self._forget_modified_caps(frame)
            plan, candidate = self._allocate(frame, goal, limits)
            if can_schedule and candidate is not None:
                unit = next(unit for unit in frame.batteries if unit.key == candidate.battery)
                self._native.schedule(frame.now, candidate, unit.max_discharge_w)
        return LiveControlResult(
            armed=self.discharge_active,
            plan=plan if self.discharge_active else None,
            authorized_discharge_w=min(
                sum(limits.unit_limit(key) for key in self._armed), limits.site_w,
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

    def discharge_power(self, frame: FleetSnapshot) -> FleetPower:
        charging = self._top_up.owned_battery_key
        available = tuple(
            power for unit in frame.batteries if unit.key != charging
            and (power := available_discharge_power(unit, frame.now)) is not None
        )
        return FleetPower(
            tuple(unit.ac for unit in frame.batteries), available, bool(self._owned_support),
        )

    def _allocate(
        self, frame: FleetSnapshot, goal: DischargeGoal, limits: DischargeLimits,
    ) -> tuple[BatteryPlan, DischargeCommand | None]:
        charging = self._top_up.owned_battery_key
        plan, command = allocate_discharge(
            frame, self._armed, limits, goal,
            charging=charging, owned_capacity=self._owned_support,
        )
        if self._top_up.engaged and (not goal.allow_partial or charging is None):
            return plan, None
        return plan, command

    def _candidate(self, frame: FleetSnapshot) -> DischargeCommand | None:
        goal = self._recheck_discharge(frame.now, self.discharge_power(frame))
        limits = DischargeLimits.from_options(self._entry.options)
        return self._allocate(frame, goal, limits)[1]

    def _authorize_discharge(self, now: datetime, command: DischargeCommand) -> bool:
        return command.battery in self._armed and self._candidate(self._read_fleet(now)) == command

    def _forget_modified_caps(self, frame: FleetSnapshot) -> None:
        for unit in frame.batteries:
            if (
                unit.key in self._owned_support and unit.max_discharge_w is not None
                and unit.max_discharge_w != self._last_confirmed_w[unit.key]
            ):
                self._owned_support.discard(unit.key)

    def _discharge_finished(self, command: DischargeCommand, confirmed: bool) -> None:
        key = command.battery
        if confirmed:
            self._last_confirmed_w[key] = command.watts
        if confirmed and command.peak and command.watts > 0 and key in self._armed:
            self._owned_support.add(key)
        else:
            self._owned_support.discard(key)
        self._changed()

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
        self._armed.clear()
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
        return bool(self._armed)

    @property
    def top_up_engaged(self) -> bool:
        return self._top_up.engaged

    @property
    def last_confirmed_w(self) -> Mapping[str, int]:
        return self._last_confirmed_w

    @property
    def discharge_request(self) -> DischargeCommand | None:
        return self._native.discharge_request

    def start_automatic(self) -> None:
        """Enable discharge management once a configured battery is ready."""
        failure = None
        for key in self._telemetry.names:
            if key in self._armed:
                continue
            try:
                self._arm(key)
            except HomeAssistantError as err:
                failure = err
        if not self.discharge_active:
            raise HomeAssistantError(str(failure or "Configure a Marstek battery in HEMS first"))
        self._save_enabled(AUTOMATIC_MANAGEMENT, True)

    def _arm(self, key: str) -> None:
        if self._closed or self._native.discharge_request is not None:
            raise HomeAssistantError("Battery control is busy")
        now = dt_util.utcnow()
        unit = self._adapter.read_battery(key, now)
        if unit is None or unit.ac is None or not unit.ac.is_fresh(now, BATTERY_MAX_AGE):
            raise HomeAssistantError("Fresh battery power readings are required")
        if unit.mode is not WorkMode.SELF:
            raise HomeAssistantError("Unit must already be in native Self Consumption")
        if not unit.discharge_ready:
            raise HomeAssistantError("Fresh SOC and a native discharge setting supporting 0 W are required")
        if self._adapter.discharge_entity(key) is None:
            raise HomeAssistantError("Native Marstek discharge setting or HA service is unavailable")
        self._armed.add(key)
        self._changed()

    def stop_automatic(self, *, include_top_up: bool = True) -> None:
        """Relinquish discharge authority; Stop HEMS also releases its own top-up."""
        self._save_enabled(AUTOMATIC_MANAGEMENT, False)
        self._armed.clear()
        self._owned_support.clear()
        if include_top_up:
            self.resume_self_consumption()
        else:
            self._refresh()

    def status(self) -> FleetStatus:
        """Return battery control state for presentation by HEMS."""
        state = self._observation
        return FleetStatus(
            automatic_enabled=self.automatic_enabled,
            configured=bool(self._telemetry.names),
            waiting_for_readbacks=self._native.waiting_for_readbacks,
            write_pending=self._native.discharge_request is not None,
            armed=frozenset(self._armed),
            owned_support=frozenset(self._owned_support),
            top_up_enabled=self._top_up.enabled,
            top_up_engaged=self._top_up.engaged,
            top_up_status=self._top_up.status,
            plan=state.live.plan if state is not None else None,
            batteries=state.batteries if state is not None else (),
        )
