"""Connect source readings, capacity forecasts, battery control and HA state.

Coordinates each evaluation and publishes HemsState to entities. Native commands
re-enter through fresh telemetry checks rather than relying on a cached display.
"""

import logging
from asyncio import Handle
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .models.battery import (
    Battery,
    FleetSnapshot,
    Setting,
)
from .planning.capacity import CapacityAssessment, CapacityEngine, Risk
from .const import (
    CAPACITY_TARGET,
    AUTOMATIC_MANAGEMENT,
    DEFAULT_CAPACITY_TARGET_W,
    DOMAIN,
    RECONCILE_INTERVAL,
    TOP_UP_POWER,
    TOP_UP_TARGET,
)
from .telemetry.collector import HemsTelemetry
from .telemetry.marstek import NativeSettingChange
from .models.telemetry import TelemetrySnapshot
from .control.executor import MarstekServiceAdapter, NativeExecutor
from .control.manager import BatteryControlManager
from .control.live import LiveControlPipeline
from .models.state import HemsState
from .settings import NUMBERS, BatteryPolicy, number_value
from .control.top_up import OffPeakTopUp, TopUpFrame

if TYPE_CHECKING:
    from . import HemsConfigEntry

_LOGGER = logging.getLogger(__name__)
_RECENT_NATIVE_CHANGES = 8


class HemsCoordinator(DataUpdateCoordinator[HemsState]):
    """Own the running HEMS components and coordinate their lifecycle.

    Coalesces entity updates, rechecks freshness on a timer, and applies option
    changes before publishing the latest readings, forecast and control results.
    """

    def __init__(self, hass: HomeAssistant, entry: HemsConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, always_update=False)
        local_tz = ZoneInfo(hass.config.time_zone)
        self._capacity = CapacityEngine(
            target_w=float(entry.options.get(CAPACITY_TARGET, DEFAULT_CAPACITY_TARGET_W)),
            local_tz=local_tz,
        )
        self.telemetry = HemsTelemetry(hass, entry.data, entry.options)
        permissions = BatteryControlManager.load_permissions(
            self.telemetry.marstek.names, entry.options
        )
        self.live = LiveControlPipeline(
            local_tz=local_tz,
            options=lambda: self.config_entry.options, permissions=permissions,
        )
        adapter = MarstekServiceAdapter(hass, self.telemetry.marstek)
        self.native = NativeExecutor(
            hass,
            entry.entry_id,
            adapter,
            self._live_frame,
            self._native_candidate,
            self._queue_refresh,
            automatic_management=lambda: self.config_entry.options.get(AUTOMATIC_MANAGEMENT, False),
        )
        self.top_up = OffPeakTopUp(
            hass, self.telemetry.marstek, adapter, local_tz, self._queue_refresh,
            charge_w=number_value(entry.options, TOP_UP_POWER),
            target_soc=number_value(entry.options, TOP_UP_TARGET),
        )
        self.battery_control = BatteryControlManager(
            hass, entry, telemetry=self.telemetry.marstek,
            native=self.native, live=self.live, top_up=self.top_up,
            permissions=permissions, refresh=self._refresh_control,
            state=lambda: self.data,
        )
        self._last_success: datetime | None = None
        self.last_battery_readbacks: dict[str, Battery] = {}
        self._native_setting_changes: deque[NativeSettingChange] = deque(
            maxlen=_RECENT_NATIVE_CHANGES
        )
        self._unsubscribers: tuple[Callable[[], None], ...] = ()
        self._scheduled: Handle | None = None
        self._stopped = False

    @callback
    def update_options(self, options: dict[str, Any]) -> None:
        """Validate and apply HEMS policy options without reloading."""
        BatteryPolicy.from_options(options)
        target = number_value(options, CAPACITY_TARGET)
        top_up_power = NUMBERS[TOP_UP_POWER].validate(number_value(options, TOP_UP_POWER))
        top_up_target = NUMBERS[TOP_UP_TARGET].validate(number_value(options, TOP_UP_TARGET))
        self.battery_control.disarm_for_policy_change(options)
        if not self.hass.config_entries.async_update_entry(self.config_entry, options=options):
            return
        self._capacity.configure_target(target)
        self.top_up.configure(top_up_power, target_soc=top_up_target)
        if self._scheduled is not None:
            self._scheduled.cancel()
            self._scheduled = None
        self.refresh_snapshot()

    @callback
    def _refresh_control(self) -> None:
        """Invalidate a queued evaluation immediately after a preference change."""
        if self._scheduled is not None:
            self._scheduled.cancel()
        self.refresh_snapshot()

    async def async_load_ownership(self) -> None:
        """Restore real native control records for reconciliation."""
        await self.native.async_load()

    @callback
    def start(self) -> None:
        """Listen to selected entities only. The timer never polls hardware."""
        self._unsubscribers = (
            async_track_state_change_event(
                self.hass,
                self.telemetry.entity_ids,
                self._source_changed,
            ),
            async_track_time_interval(self.hass, self._reconcile, RECONCILE_INTERVAL),
        )
        self.refresh_snapshot()

    @callback
    def stop(self) -> None:
        """Unsubscribe and cancel any deferred refresh."""
        self._stopped = True
        self.top_up.close()
        self.native.close()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers = ()
        if self._scheduled is not None:
            self._scheduled.cancel()
            self._scheduled = None

    @callback
    def _source_changed(self, event: Event[EventStateChangedData]) -> None:
        data = event.data
        if change := self.telemetry.marstek.setting_change(
            data["entity_id"], data["old_state"], data["new_state"]
        ):
            if (
                change.setting == Setting.CHARGE_W
                and event.context.user_id is None
                and self.top_up.owns_limit_change(change.battery, change.current)
            ) or (
                change.setting == Setting.MODE
                and self.top_up.owns_mode_change(change.battery, change.current, event.context)
            ) or self.native.observed_change(change, event.context):
                change = replace(change, source="hems_command_observed_not_confirmed")
            self._native_setting_changes.append(change)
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
        snapshot = self.telemetry.read(now)
        meter = snapshot.meter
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
        loads = snapshot.appliances
        fleet = snapshot.fleet
        for battery in fleet:
            if battery.ac is not None and battery.soc is not None and battery.mode is not None:
                self.last_battery_readbacks[battery.key] = battery
        pv = snapshot.measured_pv
        if not self._stopped:
            self.battery_control.resume_saved_controls()
        live = self.live.observe(
            self._prepare_live_frame(snapshot, assessment) if self.native.active else None,
            self.native, self.top_up,
        )
        self.top_up.observe(TopUpFrame(now, fleet, meter.power, assessment, self.native.busy))
        data = HemsState(
            meter=meter, capacity=assessment, live=live,
            appliances=loads, fleet=fleet, measured_pv=pv, evaluated_at=now,
            last_success=self._last_success,
            native_setting_changes=tuple(self._native_setting_changes),
        )
        if self.data != data:
            self.async_set_updated_data(data)

    def _live_frame(
        self, now: datetime, *, capacity: CapacityAssessment | None = None
    ) -> FleetSnapshot:
        """Read fresh entities on every executor precheck, not the published snapshot."""
        capacity = capacity if capacity is not None else self.data.capacity if self.data else None
        return self._prepare_live_frame(self.telemetry.read(now), capacity)

    def _prepare_live_frame(
        self, snapshot: TelemetrySnapshot, capacity: CapacityAssessment | None
    ) -> FleetSnapshot:
        return self.live.frame(
            now=snapshot.observed_at, capacity=capacity,
            grid=snapshot.meter.power, counter=snapshot.meter.imported_energy,
            fleet=snapshot.fleet, pv=snapshot.measured_pv,
            executor=self.native,
        )

    def _native_candidate(self, frame: FleetSnapshot):
        return self.live.candidate(frame, self.native, top_up_engaged=self.top_up.engaged,
                                   top_up_battery=self.top_up.owned_battery_key)
