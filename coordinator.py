"""Connect source readings, capacity forecasts, battery control and HA state.

Coordinates each household evaluation and publishes HemsState to entities.
"""

import logging
from asyncio import Handle
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CAPACITY_PROTECTION,
    CAPACITY_TARGET,
    DEFAULT_CAPACITY_TARGET_W,
    DOMAIN,
    RECONCILE_INTERVAL,
)
from .control.fleet import FleetBMS
from .models.battery import DischargeGoal, FleetPower
from .models.state import HemsState
from .planning.charging import ChargeInputs, ChargingPolicy
from .planning.capacity import CapacityEngine, Risk
from .planning.household import discharge_goal
from .settings import BatteryPolicy, update_number
from .telemetry.loads import HouseholdTelemetry
from .telemetry.meter import MeterTelemetry

if TYPE_CHECKING:
    from . import HemsConfigEntry

_LOGGER = logging.getLogger(__name__)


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
            hass, entry, recheck_discharge=self._recheck_discharge,
            changed=self._queue_refresh, refresh=self._refresh_control,
        )
        self._last_success: datetime | None = None
        self._unsubscribers: tuple[Callable[[], None], ...] = ()
        self._scheduled: Handle | None = None
        self._stopped = False

    @callback
    def set_capacity_target(self, watts: float) -> None:
        """Update the household import target without resetting energy evidence."""
        options = update_number(self.config_entry.options, CAPACITY_TARGET, watts)
        if not self.hass.config_entries.async_update_entry(self.config_entry, options=options):
            return
        self._capacity.configure_target(options[CAPACITY_TARGET])
        self._refresh_control()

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
        fleet = self.fleet.observe(
            now,
            discharge=lambda power: discharge_goal(
                now, meter, assessment, power, self.config_entry.options, self._local_tz,
            ),
            charge=lambda activity: self._charging.observe(
                ChargeInputs(now, meter.power, assessment, activity),
            ),
        )
        data = HemsState(
            meter=meter, capacity=assessment, live=fleet.live,
            appliances=loads, fleet=fleet.batteries, measured_pv=pv, evaluated_at=now,
            last_success=self._last_success,
            native_setting_changes=fleet.native_setting_changes,
        )
        if self.data != data:
            self.async_set_updated_data(data)

    def _recheck_discharge(self, now: datetime, power: FleetPower) -> DischargeGoal:
        capacity = self.data.capacity if self.data else None
        return discharge_goal(
            now, self._meter.read(now), capacity, power, self.config_entry.options, self._local_tz,
        )
