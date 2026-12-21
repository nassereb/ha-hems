"""Connect source readings, capacity forecasts, battery control and HA state.

Coordinates each household evaluation and publishes HemsState to entities.
"""

import logging
from asyncio import Handle
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AUTOMATIC_MANAGEMENT,
    CAPACITY_PROTECTION,
    CAPACITY_TARGET,
    DEFAULT_CAPACITY_TARGET_W,
    DOMAIN,
    OFF_PEAK_TOP_UP,
    RECONCILE_INTERVAL,
    TOP_UP_POWER,
    TOP_UP_TARGET,
)
from .control.fleet import FleetBMS
from .diagnostics import battery_control_status
from .models.appliances import Appliance
from .models.battery import (
    Battery, DischargeGoal, DischargeLimits, FleetPower, LiveControlResult, NativeSettingChange,
)
from .models.readings import MeterSnapshot, Reading
from .planning.charging import ChargeInputs, ChargingPolicy
from .planning.capacity import CapacityAssessment, CapacityEngine, Risk
from .planning.household import discharge_goal, net_demand
from .settings import (
    FLEET_MAX_DISCHARGE, FLEET_MAX_DISCHARGE_SETTING, NUMBERS, BatteryPolicy,
    discharge_limits, number_value, update_number,
)
from .telemetry.loads import HouseholdTelemetry
from .telemetry.marstek import BATTERY_DEVICES
from .telemetry.meter import MeterTelemetry

if TYPE_CHECKING:
    from . import HemsConfigEntry

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HemsState:
    """One published evaluation shared by sensors and diagnostics.

    Includes source readings, the quarter forecast, control results and recent
    setting changes, with timestamps for the evaluation and last usable meter data.
    """

    meter: MeterSnapshot
    capacity: CapacityAssessment
    live: LiveControlResult
    appliances: tuple[Appliance, ...]
    fleet: tuple[Battery, ...]
    measured_pv: Reading[float] | None
    evaluated_at: datetime
    last_success: datetime | None
    net_demand_w: float | None = None
    native_setting_changes: tuple[NativeSettingChange, ...] = ()

    @property
    def meter_ready(self) -> bool:
        return self.meter.power is not None and self.meter.imported_energy is not None


class HemsCoordinator(DataUpdateCoordinator[HemsState]):
    """Own the running HEMS components and coordinate their lifecycle.

    Coalesces entity updates, rechecks freshness on a timer, and applies option
    changes before publishing the latest readings, forecast and control results.
    """

    def __init__(self, hass: HomeAssistant, entry: HemsConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, always_update=False)
        self._local_tz = ZoneInfo(hass.config.time_zone)
        self._capacity = CapacityEngine(
            target_w=float(entry.options.get(CAPACITY_TARGET, DEFAULT_CAPACITY_TARGET_W)),
        )
        self._meter = MeterTelemetry(hass, entry.data)
        self._household = HouseholdTelemetry(hass, entry.options)
        self._charging = ChargingPolicy(self._local_tz)
        self.fleet = FleetBMS(
            hass, entry.options.get(BATTERY_DEVICES, ()),
            recheck_discharge=self._recheck_discharge, changed=self._queue_refresh,
        )
        self.fleet.configure_charge(
            number_value(entry.options, TOP_UP_POWER), number_value(entry.options, TOP_UP_TARGET),
        )
        self._last_success: datetime | None = None
        self._unsubscribers: tuple[Callable[[], None], ...] = ()
        self._scheduled: Handle | None = None
        self._stopped = False

    @callback
    def set_number(self, key: str, value: float) -> None:
        """Validate and save a household setting, then apply it to its owner."""
        options = update_number(self.config_entry.options, key, value)
        if key == CAPACITY_TARGET:
            if self.hass.config_entries.async_update_entry(self.config_entry, options=options):
                self._capacity.configure_target(options[CAPACITY_TARGET])
                self._refresh_control()
            return
        charge_w = NUMBERS[TOP_UP_POWER].validate(number_value(options, TOP_UP_POWER))
        target_soc = NUMBERS[TOP_UP_TARGET].validate(number_value(options, TOP_UP_TARGET))
        if self.hass.config_entries.async_update_entry(self.config_entry, options=options):
            self.fleet.configure_charge(charge_w, target_soc)
            self._refresh_control()

    @callback
    def set_max_discharge(self, watts: int) -> None:
        """Save the combined ceiling for automatic discharge."""
        limit = FLEET_MAX_DISCHARGE_SETTING.validate(watts)
        options = {**self.config_entry.options, FLEET_MAX_DISCHARGE: limit}
        if self.hass.config_entries.async_update_entry(self.config_entry, options=options):
            self._refresh_control()

    @property
    def automatic_enabled(self) -> bool:
        return self.config_entry.options.get(AUTOMATIC_MANAGEMENT) is True

    @property
    def top_up_enabled(self) -> bool:
        return self.config_entry.options.get(OFF_PEAK_TOP_UP) is True

    def _save_control(self, key: str, enabled: bool) -> None:
        if self.config_entry.options.get(key) is not enabled:
            self.hass.config_entries.async_update_entry(
                self.config_entry, options={**self.config_entry.options, key: enabled},
            )

    @callback
    def start_automatic(self) -> None:
        self.fleet.arm_discharge()
        self._save_control(AUTOMATIC_MANAGEMENT, True)

    @callback
    def stop_automatic(self) -> None:
        self._save_control(AUTOMATIC_MANAGEMENT, False)
        self.fleet.disarm_discharge()
        self._refresh_control()

    @callback
    def enable_top_up(self) -> None:
        self.fleet.enable_top_up()
        self._save_control(OFF_PEAK_TOP_UP, True)
        self._refresh_control()

    @callback
    def disable_top_up(self) -> None:
        self.fleet.resume_self_consumption()
        self._save_control(OFF_PEAK_TOP_UP, False)
        self._refresh_control()

    @callback
    def stop_hems(self) -> None:
        self._save_control(AUTOMATIC_MANAGEMENT, False)
        self.fleet.disarm_discharge()
        self.disable_top_up()

    @callback
    def set_discharge_preference(self, key: str, enabled: bool) -> None:
        if key != CAPACITY_PROTECTION:
            raise ValueError("Unknown battery preference")
        self.hass.config_entries.async_update_entry(
            self.config_entry, options={**self.config_entry.options, key: enabled}
        )
        self._refresh_control()

    @property
    def peak_reserve(self) -> int:
        return BatteryPolicy.from_options(self.config_entry.options).peak_soc_reserve

    @property
    def battery_control_status(self) -> str:
        return battery_control_status(self.fleet.status(), automatic_enabled=self.automatic_enabled)

    @property
    def top_up_status(self) -> str:
        if self.fleet.waiting_for_charge_request:
            return self._charging.waiting_reason or "Waiting for off-peak charging"
        return self.fleet.top_up_status

    @property
    def capacity_status(self) -> str:
        if not self.config_entry.options.get(CAPACITY_PROTECTION, True):
            return "Off · quarter-hour monitoring continues"
        if not self.fleet.discharge_active:
            return "Monitoring only · automatic battery control is inactive"
        if self.fleet.top_up_engaged:
            return "Available on other eligible batteries while top-up releases its battery"
        return "Available to help limit quarter-hour import"

    @callback
    def _refresh_control(self) -> None:
        """Invalidate a queued evaluation immediately after a preference change."""
        if self._scheduled is not None:
            self._scheduled.cancel()
        self.refresh_snapshot()

    @callback
    def start(self) -> None:
        """Listen to selected entities only. The timer never polls hardware."""
        self._unsubscribers = (
            async_track_state_change_event(
                self.hass,
                self._meter.entity_ids | self._household.entity_ids,
                self._source_changed,
            ),
            async_track_state_change_event(self.hass, self.fleet.entity_ids, self._battery_changed),
            async_track_time_interval(self.hass, self._reconcile, RECONCILE_INTERVAL),
        )
        self.refresh_snapshot()

    @callback
    def stop(self) -> None:
        """Unsubscribe and cancel any deferred refresh."""
        self._stopped = True
        self.fleet.close()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers = ()
        if self._scheduled is not None:
            self._scheduled.cancel()
            self._scheduled = None

    async def async_stop(self) -> None:
        self.stop()
        await self.fleet.async_close()

    @callback
    def _source_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._queue_refresh()

    @callback
    def _battery_changed(self, event: Event[EventStateChangedData]) -> None:
        self.fleet.source_changed(event)
        self._queue_refresh()

    @callback
    def _queue_refresh(self) -> None:
        if not self._stopped and self._scheduled is None:
            self._scheduled = self.hass.loop.call_soon(self.refresh_snapshot)

    @callback
    def _reconcile(self, _now: datetime) -> None:
        self._queue_refresh()

    @callback
    def refresh_snapshot(self) -> None:
        """Publish the latest normalized measurements and indicate stale inputs."""
        self._scheduled = None
        now = dt_util.utcnow()
        meter = self._meter.read(now)
        assessment = self._capacity.observe(now, meter)
        if all((meter.power, assessment.evidence)) and assessment.risk in {
            Risk.WITHIN_TARGET,
            Risk.AT_RISK,
            Risk.UNAVOIDABLE,
        }:
            self._last_success = now
        previous = self.data.capacity.risk if self.data is not None else None
        notable = {Risk.AT_RISK, Risk.UNAVOIDABLE, Risk.METER_CONFLICT}
        if assessment.risk != previous and (assessment.risk in notable or previous in notable):
            _LOGGER.info(
                "Capacity status %s -> %s; target %.0f W, forecast %s W",
                previous,
                assessment.risk,
                assessment.target_w,
                round(assessment.predicted_final_w)
                if assessment.predicted_final_w is not None
                else "unknown",
            )
        loads = self._household.read(now)
        pv = self._household.solar(now)
        frame = self.fleet.observe_batteries(now)
        self.fleet.restore_controls(discharge=self.automatic_enabled, top_up=self.top_up_enabled)
        options = self.config_entry.options
        goal = None
        if self.fleet.discharge_active:
            goal = discharge_goal(
                now, meter, assessment, self.fleet.discharge_power(frame),
                options, self._local_tz,
            )
        live = self.fleet.apply_discharge(frame, goal, discharge_limits(options))
        # A queued discharge can make the fleet temporarily unavailable to charge.
        charge = self._charging.observe(
            ChargeInputs(now, meter.power, assessment, self.fleet.charge_activity(frame)),
            target_soc=number_value(options, TOP_UP_TARGET),
        )
        self.fleet.apply_charge(frame, charge)
        data = HemsState(
            meter=meter, capacity=assessment, live=live,
            appliances=loads, fleet=frame.batteries, measured_pv=pv, evaluated_at=now,
            last_success=self._last_success,
            net_demand_w=net_demand(now, meter.power, tuple(unit.ac for unit in frame.batteries)),
            native_setting_changes=self.fleet.native_setting_changes,
        )
        if self.data != data:
            self.async_set_updated_data(data)

    def _recheck_discharge(self, now: datetime, power: FleetPower) -> tuple[DischargeGoal, DischargeLimits]:
        capacity = self.data.capacity if self.data else None
        options = self.config_entry.options
        goal = discharge_goal(now, self._meter.read(now), capacity, power, options, self._local_tz)
        return goal, discharge_limits(options)
