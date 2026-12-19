"""Supervise optional off-peak charging through Marstek's native SOC target.

Charges one battery per balancing step when grid headroom allows, then verifies
the return to Self Consumption. Failed releases retain ownership and retry.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..models.battery import IDLE_W, Battery, WorkMode
from ..planning.capacity import CapacityAssessment, Risk, quarter_at
from ..const import (
    DEFAULT_TOP_UP_POWER_W, DEFAULT_TOP_UP_TARGET_SOC, MAX_TOP_UP_POWER_W,
    METER_MAX_AGE, TOP_UP_POWER, TOP_UP_TARGET,
)
from ..settings import NUMBERS
from ..telemetry.marstek import (
    TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, fresh_state, top_up_soc_range,
)
from ..models.readings import Reading
from .executor import MarstekServiceAdapter

STEP_SOC = 5
_MARGIN_W = 100
_DRIVER_ECHO = timedelta(seconds=4)
_RELEASE_SETTLE = timedelta(seconds=2)
_STOP_BUFFER = timedelta(seconds=30)
_ROLLOVER_GRACE = timedelta(seconds=5)
_WRITE_TIMEOUT = 15
_READ_TIMEOUT = 35
_RETRY_DELAYS = (30, 60, 120, 300)
_LOGGER = logging.getLogger(__name__)


def off_peak(now: datetime, local_tz: tzinfo) -> bool:
    """Weekends and weekday nights, in the installation's local time."""
    local = now.astimezone(local_tz)
    return local.weekday() >= 5 or local.hour < 7 or local.hour >= 22


@dataclass(frozen=True, slots=True)
class TopUpFrame:
    """Battery readings, grid headroom and native-control activity for one check."""

    now: datetime
    batteries: tuple[Battery, ...]
    grid: Reading[float] | None
    capacity: CapacityAssessment
    native_busy: bool

    def battery(self, key: str) -> Battery | None:
        return next((unit for unit in self.batteries if unit.key == key), None)

    def has_headroom(
        self, now: datetime, already_charging_w: float = 0,
        *, charge_w: int = DEFAULT_TOP_UP_POWER_W,
    ) -> bool:
        capacity = self.capacity
        return (
            self.has_fresh_grid(now)
            and capacity.quarter == quarter_at(now)
            and capacity.risk is Risk.WITHIN_TARGET
            and capacity.evidence is not None
            and timedelta(0) <= now - capacity.evidence.as_of <= METER_MAX_AGE
            and capacity.remaining_allowed_average_w is not None
            and max(0, self.grid.value + max(0, charge_w - already_charging_w)) + _MARGIN_W
            <= min(capacity.target_w, capacity.remaining_allowed_average_w)
        )

    def has_fresh_grid(self, now: datetime) -> bool:
        return (
            not self.native_busy
            and timedelta(0) <= now - self.now <= METER_MAX_AGE
            and self.grid is not None
            and self.grid.is_fresh(now, METER_MAX_AGE)
        )


def next_battery(
    batteries: tuple[Battery, ...], target_soc: int = DEFAULT_TOP_UP_TARGET_SOC
) -> tuple[str, float] | None:
    """Fill the lowest unit first; never request a step beyond the shared goal."""
    eligible = (b for b in batteries if b.soc is not None and 0 <= b.soc < target_soc)
    if (unit := min(eligible, key=lambda b: (b.soc, b.key), default=None)) is not None:
        return unit.key, min(target_soc, unit.soc + STEP_SOC)
    return None


class _PauseTopUp(Exception):
    """Normal pause; release the battery without treating the pause as a fault."""


class OffPeakTopUp:
    """Own a charging step from native target setup through verified release.

    Watches power, SOC and headroom while Marstek charges. Recovery keeps this
    battery reserved and prevents the next charge until handoff is confirmed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        telemetry: MarstekTelemetry,
        adapter: MarstekServiceAdapter,
        local_tz: tzinfo,
        changed: Callable[[], None],
        *,
        charge_w: int = DEFAULT_TOP_UP_POWER_W,
        target_soc: int = DEFAULT_TOP_UP_TARGET_SOC,
    ) -> None:
        self._hass = hass
        self._telemetry = telemetry
        self._adapter = adapter
        self._local_tz = local_tz
        self._changed = changed
        self._configured_charge_w = NUMBERS[TOP_UP_POWER].validate(charge_w)
        self._target_soc = NUMBERS[TOP_UP_TARGET].validate(target_soc)
        self._session_charge_w: int | None = None
        self.native_target_soc: int | None = None
        self._bindings: dict[str, TopUpControls] = {}
        self._frame: TopUpFrame | None = None
        self._rollover_from: TopUpFrame | None = None
        self._charging_confirmed = False
        self._reports = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._owned: str | None = None
        self._blocked = False
        self._retry_after: datetime | None = None
        self._release_failures = 0
        self._recovery_alerted = False
        self.temporary_charge_limit: tuple[str, int, int] | None = None
        self._mode_handover: tuple[str, WorkMode, Context] | None = None
        self._closed = False
        self._resume_after: datetime | None = None
        self.enabled = False
        self.status = "Off"

    @property
    def configured_charge_w(self) -> int:
        return self._configured_charge_w

    @property
    def charge_w(self) -> int:
        """Keep the active step's power stable through confirmation and release."""
        return self._session_charge_w if self._session_charge_w is not None else self._configured_charge_w

    @property
    def target_soc(self) -> int:
        return self._target_soc

    def configure(self, charge_w: int, *, target_soc: int | None = None) -> None:
        """Keep step power stable; a lower target can stop charging immediately."""
        power = NUMBERS[TOP_UP_POWER].validate(charge_w)
        target = self._target_soc if target_soc is None else NUMBERS[TOP_UP_TARGET].validate(target_soc)
        self._configured_charge_w = power
        self._target_soc = target
        self._reports.set()  # Wake the charging loop even if no sensor has changed.

    @property
    def engaged(self) -> bool:
        """Retain ownership throughout charging and the verified RS485 handoff."""
        return self._task is not None or self._owned is not None

    @property
    def owned_battery_key(self) -> str | None:
        """Keep discharge commands away from this unit until release is verified."""
        return self._owned

    @property
    def battery(self) -> str | None:
        return self._telemetry.names.get(self._owned) if self._owned else None

    def _value(self, entity: str, now: datetime) -> str | None:
        if (state := fresh_state(self._hass, entity, now, TOP_UP_MAX_AGE)) is not None:
            return state.state
        return None

    def enable(self, *, restoring: bool = False) -> None:
        if self.enabled:
            return
        bindings = self._telemetry.top_up_controls()
        if len(bindings) != 3:
            raise HomeAssistantError("Enable the three RS485 charging entities on all batteries")
        if self._closed:
            raise HomeAssistantError("HEMS is shutting down")
        self._bindings = bindings
        # Rearming must not erase a pending release or its retry delay.
        self.enabled = True
        if self._retry_after is None:
            self.status = "Waiting for off-peak charging"
        self._changed()

    def disable(self) -> None:
        if self.enabled:
            self.enabled = False
            if not self.engaged:
                self.status = "Off"
            self._reports.set()
            self._changed()

    def close(self) -> None:
        self._closed = True
        self.disable()
        if self._task:
            self._task.cancel()

    def owns_limit_change(self, key: str, value: str | float) -> bool:
        managed = self.temporary_charge_limit
        return managed is not None and key == managed[0] and value in managed[1:]

    @property
    def temporary_manual_battery(self) -> str | None:
        return self._mode_handover[0] if self._mode_handover is not None else None

    def owns_mode_change(self, key: str, value: str | float, context: Context) -> bool:
        handover = self._mode_handover
        return (
            handover is not None
            and (key, value) == handover[:2]
            and (
                context.id == handover[2].id
                or context.parent_id == handover[2].id
                or (context.user_id is None and context.parent_id is None)
            )
        )

    def observe(self, frame: TopUpFrame) -> None:
        if self._frame is not None and quarter_at(self._frame.now) != quarter_at(frame.now):
            self._rollover_from = self._frame if self._charging_confirmed else None
        if frame.capacity.quarter == quarter_at(frame.now) and (
            frame.capacity.risk is not Risk.WAITING or frame.capacity.evidence is not None
        ):
            # Once evidence (or a fault) arrives, this quarter cannot reopen grace.
            self._rollover_from = None
        self._frame = frame
        self._reports.set()
        if self._closed or self._task:
            return
        if self._retry_after is not None and frame.now < self._retry_after:
            return
        if not self.enabled and self._owned is None:
            return
        if self._owned is None and any(b.soc_target is None for b in self._bindings.values()):
            # An entity enabled after HEMS startup can become ready without a toggle.
            bindings = self._telemetry.top_up_controls()
            if len(bindings) == 3:
                self._bindings = bindings
        # Taking control is explicit: when On, stop an existing override rather than
        # rejecting enable or assuming its power/mode already matches a HEMS charge.
        overrides = {key: self._value(b.control, frame.now) for key, b in self._bindings.items()}
        recovery = self._owned or next(
            (key for key, value in overrides.items() if value == "on"), None
        )
        if recovery is not None:
            if frame.native_busy:
                self.status = "Waiting for battery control to settle"
                return
            self._owned = recovery
            self._task = self._hass.async_create_background_task(
                self._recover(recovery), "HEMS reconcile top-up"
            )
            return
        self._blocked = False
        self._retry_after = None
        if any(value != "off" for value in overrides.values()):
            self.status = "Waiting for RS485 readings"
            return
        if any(b.soc_target is None for b in self._bindings.values()):
            self.status = "Waiting for Marstek Charge to SOC; enable it on each battery"
            return
        choice = next_battery(frame.batteries, self.target_soc)
        if (
            choice is None
            and len(frame.batteries) == 3
            and all(b.soc is not None for b in frame.batteries)
        ):
            self.status = f"All batteries at or above {self.target_soc}%"
        elif not self._in_window(frame.now):
            self.status = "Waiting for off-peak hours"
        elif not frame.has_headroom(frame.now, charge_w=self.charge_w):
            self.status = "Waiting for grid headroom"
        elif (
            choice is None
            or not self._fleet_idle(frame)
            or self._resume_after is not None
            and frame.now < self._resume_after
        ):
            self.status = "Waiting for batteries to be idle"
        else:
            key, goal = choice
            native = top_up_soc_range(self._hass, self._bindings[key], frame.now)
            if native is None:
                self.status = "Waiting for Marstek Charge to SOC; enable it on each battery"
                return
            goal = native.below(goal)
            if goal is None or goal <= frame.battery(key).soc:
                self.status = "Top-up target is outside the battery's Charge to SOC range"
                return
            self._session_charge_w = self._configured_charge_w
            self._owned = key
            self.status = "Starting top-up"
            self._task = self._hass.async_create_background_task(
                self._run(key, goal), "HEMS off-peak battery top-up"
            )

    def _fleet_idle(self, frame: TopUpFrame, charging: str | None = None) -> bool:
        return len(frame.batteries) == len(self._bindings) == 3 and all(
            unit.key in self._bindings
            and (
                unit.key == charging
                or self._value(self._bindings[unit.key].control, frame.now) == "off"
            )
            and unit.mode is WorkMode.SELF
            and unit.soc is not None
            and unit.max_discharge_w == 0
            and unit.ac is not None
            and (
                -self.charge_w <= unit.ac.value <= IDLE_W
                if unit.key == charging
                else abs(unit.ac.value) <= IDLE_W
            )
            for unit in frame.batteries
        )

    def _in_window(self, now: datetime) -> bool:
        return off_peak(now, self._local_tz) and off_peak(now + _STOP_BUFFER, self._local_tz)

    def _may_continue(self, key: str | None = None, *, at_target: bool = False) -> bool:
        frame = self._frame
        now = dt_util.utcnow()
        if (
            frame is None
            or not self.enabled
            or self._closed
            or not self._in_window(now)
            or not self._fleet_idle(frame, key)
        ):
            return False
        unit = frame.battery(key) if key else None
        if not at_target and unit is not None and unit.soc is not None and unit.soc >= self.target_soc:
            return False
        if self.native_target_soc is not None and self.native_target_soc > self.target_soc:
            return False  # Replace a higher native target before allowing further charging.
        charging = max(0, -unit.ac.value) if unit is not None and unit.ac is not None else 0
        return frame.has_headroom(now, charging, charge_w=self.charge_w) or (
            key is not None and self._rollover_headroom(key, now)
        )

    def _rollover_headroom(self, key: str, now: datetime) -> bool:
        """Bridge only the first missing energy report, never a new charge."""
        frame = self._frame
        quarter = quarter_at(now)
        if (
            not self._charging_confirmed or key != self._owned
            or self.native_target_soc is None
            or not quarter.start <= now < quarter.start + _ROLLOVER_GRACE
            or frame is None or not frame.has_fresh_grid(now)
            or not self._power_confirmed(key, now - TOP_UP_MAX_AGE, charging=True)
        ):
            return False
        previous = self._rollover_from
        if quarter_at(frame.now).end == quarter.start:
            previous = frame  # No observation at all since the boundary yet.
        elif not (
            frame.capacity.quarter == quarter
            and frame.capacity.risk is Risk.WAITING
            and frame.capacity.evidence is None
        ):
            return False
        unit = previous.battery(key) if previous is not None else None
        return (
            previous is not None
            and previous.capacity.quarter.end == quarter.start
            and timedelta(0) <= now - previous.now <= METER_MAX_AGE
            and previous.capacity.evidence is not None
            and timedelta(0) <= now - previous.capacity.evidence.as_of <= METER_MAX_AGE
            and previous.capacity.target_w == frame.capacity.target_w
            and unit is not None and unit.ac is not None
            and unit.ac.is_fresh(previous.now, TOP_UP_MAX_AGE)
            and previous.has_headroom(previous.now, max(0, -unit.ac.value), charge_w=self.charge_w)
            # Grid power already includes this charge. Do not add it again or
            # invent a zero-energy baseline for the unmeasured new quarter.
            and max(0, frame.grid.value) + _MARGIN_W < frame.capacity.target_w
        )

    async def _wait_for_report(self) -> None:
        """Recheck at the boundary and its fixed deadline even without events."""
        now = dt_util.utcnow()
        quarter = quarter_at(now)
        deadline = quarter.start + _ROLLOVER_GRACE
        if now >= deadline:
            deadline = quarter.end
        if self._frame is not None:
            deadline = min(deadline, self._frame.now + METER_MAX_AGE)
            if self._frame.grid is not None:
                deadline = min(deadline, self._frame.grid.reported_at + METER_MAX_AGE)
            evidence = self._frame.capacity.evidence
            if evidence is None and self._rollover_from is not None:
                evidence = self._rollover_from.capacity.evidence
            if evidence is not None:
                deadline = min(deadline, evidence.as_of + METER_MAX_AGE)
        try:
            await asyncio.wait_for(self._reports.wait(), max(0.001, (deadline - now).total_seconds()))
        except TimeoutError:
            pass

    async def _wait(
        self, check: Callable[[], bool], key: str | None = None, limit: int | None = None,
        *, at_target: bool = False,
    ) -> None:
        async with asyncio.timeout(_READ_TIMEOUT):
            while True:
                if key is not None:
                    self._check_ac_limit(key)
                    if limit is not None and not self._charge_ceiling_is_set(key, limit):
                        raise HomeAssistantError("Native charge ceiling changed or went stale")
                if self._closed or key is not None and not self._may_continue(key, at_target=at_target):
                    raise _PauseTopUp
                if check():
                    return
                self._reports.clear()
                if key is not None and self._charging_confirmed:
                    await self._wait_for_report()
                else:
                    await self._reports.wait()

    async def _write(
        self, key: str, controls: TopUpControls, entity: str, service: str, **data
    ) -> datetime:
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await self._adapter.write_top_up(
                key, controls, entity, service, charge_w=self.charge_w, **data
            )
        return dt_util.utcnow() + _DRIVER_ECHO

    def _confirmed(self, entity: str, expected: str | int, after: datetime) -> bool:
        now = dt_util.utcnow()
        state = fresh_state(self._hass, entity, now, TOP_UP_MAX_AGE)
        if state is None or state.last_reported <= after:
            return False
        if isinstance(expected, str):
            return state.state == expected
        try:
            return float(state.state) == expected
        except ValueError:
            return False

    def _power_confirmed(self, key: str, after: datetime, *, charging: bool) -> bool:
        unit = self._frame.battery(key) if self._frame else None
        if (
            unit is None
            or unit.ac is None
            or unit.ac.reported_at <= after
            or not unit.ac.is_fresh(dt_util.utcnow(), TOP_UP_MAX_AGE)
        ):
            return False
        if charging:
            return -self.charge_w <= unit.ac.value < -IDLE_W
        return unit.mode is WorkMode.SELF and abs(unit.ac.value) <= IDLE_W

    def _check_ac_limit(self, key: str) -> None:
        unit = self._frame.battery(key) if self._frame else None
        if unit and unit.ac and unit.ac.value < -self.charge_w:
            raise HomeAssistantError("Observed charging exceeded the top-up power limit")

    def _charge_ceiling_is_set(self, key: str, limit: int) -> bool:
        return self._confirmed(
            self._bindings[key].charge_limit, limit, dt_util.utcnow() - TOP_UP_MAX_AGE
        )

    async def _recover(self, key: str) -> None:
        try:
            await self._release(key, self._bindings[key])
        except (HomeAssistantError, TimeoutError, _PauseTopUp) as err:
            await self._retry_release(key, err)
        finally:
            self._task = None
            self._changed()

    async def _notification(self, key: str, message: str | None, *, conflict: bool = False) -> None:
        """Report persistent faults without allowing alert delivery to block recovery."""
        service = "dismiss" if message is None else "create"
        data = {"notification_id": f"hems_top_up_{'limit' if conflict else 'release'}_{key}"}
        if message is not None:
            data.update(title="HEMS battery top-up", message=message)
        if not self._hass.services.has_service("persistent_notification", service):
            return
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._hass.services.async_call(
                    "persistent_notification", service, data, blocking=True
                )
        except (HomeAssistantError, TimeoutError):
            _LOGGER.warning("Could not update HEMS top-up notification for %s", key)

    async def _retry_release(self, key: str, err: Exception) -> None:
        """Retain ownership and retry stops even outside charging hours or when disabled."""
        self._release_failures += 1
        delay = _RETRY_DELAYS[min(self._release_failures - 1, len(_RETRY_DELAYS) - 1)]
        self._retry_after = dt_util.utcnow() + timedelta(seconds=delay)
        self._blocked = True
        self.status = f"Could not confirm charging stopped; retrying in {delay}s"
        _LOGGER.warning("Top-up release unconfirmed for %s (%s); retrying in %ss",
                        key, type(err).__name__, delay)
        if self._release_failures >= 3 and not self._recovery_alerted:
            self._recovery_alerted = True
            name = self._telemetry.names.get(key, key)
            await self._notification(key, f"Could not confirm charging stopped on {name}. "
                                     "Check RS485 and battery settings. HEMS is retrying "
                                     "automatically and will not charge another battery meanwhile.")

    async def _set_handover_mode(self, key: str, controls: TopUpControls, mode: WorkMode) -> datetime:
        entity = self._telemetry.control_entity(key, "user_work_mode")
        if entity is None:
            raise HomeAssistantError("Verified Marstek work mode binding changed")
        context = Context()
        self._mode_handover = key, mode, context
        after = await self._write(
            key, controls, entity, "select_option", option=mode.value, handover_context=context
        )
        await self._wait(lambda: self._confirmed(entity, mode.value, after))
        return after

    async def _standby_for_release(self, key: str, controls: TopUpControls) -> None:
        after = await self._write(key, controls, controls.mode, "select_option", option="standby")

        def stopped() -> bool:
            unit = self._frame.battery(key) if self._frame else None
            return (
                self._confirmed(controls.mode, "standby", after)
                and unit is not None and unit.ac is not None
                and unit.ac.reported_at > after
                and unit.ac.is_fresh(dt_util.utcnow(), TOP_UP_MAX_AGE)
                and abs(unit.ac.value) <= IDLE_W
            )

        await self._wait(stopped)

    async def _release(self, key: str, controls: TopUpControls) -> None:
        self.status = "Releasing RS485 control"
        self._changed()
        mode_entity = self._telemetry.control_entity(key, "user_work_mode")
        fresh_after = dt_util.utcnow() - TOP_UP_MAX_AGE
        stopped_in_self = (
            mode_entity is not None
            and self._confirmed(mode_entity, WorkMode.SELF.value, fresh_after)
            and self._power_confirmed(key, fresh_after, charging=False)
        )
        # Native completion needs only RS485-off. Selecting Manual can activate
        # an onboard charging schedule, even after Charge to SOC has stopped.
        if not stopped_in_self and self._value(controls.control, dt_util.utcnow()) != "off":
            try:
                await self._standby_for_release(key, controls)
            except (HomeAssistantError, TimeoutError):
                # Interrupted charges still get a direct stop if standby fails.
                pass

        def released() -> bool:
            return (
                self._confirmed(controls.control, "off", after)
                and mode_entity is not None
                and self._confirmed(mode_entity, WorkMode.SELF.value, after)
                and self._power_confirmed(key, after, charging=False)
            )

        try:
            try:
                after = await self._write(key, controls, controls.control, "turn_off")
                after += _RELEASE_SETTLE
                await self._wait(lambda: self._confirmed(controls.control, "off", after))
            except (HomeAssistantError, TimeoutError):
                # Some firmware rejects direct Off. Reassert Self Consumption
                # explicitly, even when already selected; never enter Manual.
                await self._standby_for_release(key, controls)
                await self._set_handover_mode(key, controls, WorkMode.SELF)
                after = await self._write(key, controls, controls.control, "turn_off")
                after += _RELEASE_SETTLE
                await self._wait(lambda: self._confirmed(controls.control, "off", after))
            # A failed handover may have left HEMS's intermediate Manual mode behind.
            unit = self._frame.battery(key) if self._frame else None
            if unit is not None and unit.mode is WorkMode.MANUAL:
                after = max(after, await self._set_handover_mode(key, controls, WorkMode.SELF))
            await self._wait(released)
        finally:
            self._mode_handover = None
        if self.temporary_charge_limit is not None:
            _, previous, temporary = self.temporary_charge_limit
            reported = self._value(controls.charge_limit, dt_util.utcnow())
            try:
                watts = float(reported) if reported is not None else None
            except ValueError as err:
                raise HomeAssistantError("Invalid charge limit readback") from err
            if watts == temporary:
                cap_after = await self._write(
                    key,
                    controls,
                    controls.charge_limit,
                    "set_value",
                    value=previous,
                    restore_from=temporary,
                )
                await self._wait(
                    lambda: self._confirmed(controls.charge_limit, previous, cap_after)
                    and released()
                )
            elif watts is None or not 0 <= watts <= MAX_TOP_UP_POWER_W:
                raise HomeAssistantError("Charge limit readback is missing or invalid")
            elif watts != previous:
                _LOGGER.warning("Preserving charge limit changed outside HEMS for %s: %s W",
                                key, watts)
                await self._notification(key, "A charge-power limit was changed outside HEMS "
                                         f"on {self._telemetry.names.get(key, key)}. "
                                         f"The newer {watts:g} W setting was preserved.", conflict=True)
        # Recheck after cap restoration/notifications too: RS485-off alone must
        # never free ownership if physical charging has resumed in the meantime.
        await self._wait(released)
        self.temporary_charge_limit = None
        self._owned = None
        self._session_charge_w = None
        self.native_target_soc = None
        self._blocked = False
        self._retry_after = None
        self._release_failures = 0
        if self._recovery_alerted:
            await self._notification(key, None)
            self._recovery_alerted = False
        self.status = "Waiting for the next top-up" if self.enabled else "Off"
        self._resume_after = dt_util.utcnow() + _STOP_BUFFER

    async def _prepare_charge_limit(self, key: str, controls: TopUpControls) -> int:
        unit = self._frame.battery(key) if self._frame else None
        previous = unit.max_charge_w if unit else None
        if previous is None or not 0 < previous <= MAX_TOP_UP_POWER_W or previous != int(previous):
            raise HomeAssistantError("Fresh native charge limit is required")
        limit = min(int(previous), self.charge_w)
        if limit != previous:
            self.temporary_charge_limit = key, int(previous), limit
            after = await self._write(
                key, controls, controls.charge_limit, "set_value", value=limit
            )
            await self._wait(lambda: self._confirmed(controls.charge_limit, limit, after), key)
        elif not self._charge_ceiling_is_set(key, limit):
            raise HomeAssistantError("Native charge limit is unconfirmed")
        return limit

    async def _run(self, key: str, goal: float) -> None:
        controls = self._bindings[key]
        requested = False
        fault = False
        try:
            unit = self._frame.battery(key) if self._frame else None
            if (
                not self._may_continue()
                or unit is None or unit.soc is None
                or unit.soc >= min(goal, self.target_soc)
            ):
                return
            if self._value(controls.mode, dt_util.utcnow()) not in {"standby", "charge"}:
                raise HomeAssistantError("Unsupported force mode before charging")
            native = top_up_soc_range(self._hass, controls, dt_util.utcnow())
            goal = native.below(min(goal, self.target_soc)) if native is not None else None
            if goal is None or goal <= unit.soc:
                raise HomeAssistantError("A supported native Charge to SOC target is required")
            limit = await self._prepare_charge_limit(key, controls)
            if not self._may_continue():
                return
            requested = True  # A timed-out service could still have taken effect.
            control_after = await self._write(key, controls, controls.control, "turn_on")
            # Clear any retained force command immediately, before waiting for a poll.
            after = await self._write(
                key, controls, controls.mode, "select_option", option="standby"
            )
            await self._wait(
                lambda: self._confirmed(controls.control, "on", control_after)
                and self._confirmed(controls.mode, "standby", after)
                and self._power_confirmed(key, after, charging=False), key, limit
            )
            power_after = await self._write(
                key, controls, controls.power, "set_value", value=self.charge_w
            )
            await self._wait(
                lambda: self._confirmed(controls.power, self.charge_w, power_after), key, limit
            )
            # 42011 activates the battery's bounded SOC mode. A later 42010=charge
            # would select ordinary forced charging instead, defeating delegation.
            self.native_target_soc = goal
            after = await self._write(key, controls, controls.soc_target, "set_value",
                                      value=goal, goal_soc=goal)
            await self._wait(
                lambda: (
                    self._confirmed(controls.soc_target, goal, after)
                    and (self._power_confirmed(key, after, charging=True)
                         or self._frame.battery(key).soc >= goal
                         and self._power_confirmed(key, after, charging=False))
                ),
                key,
                limit,
            )
            self._charging_confirmed = True
            self.status = "Charging"
            self._changed()
            while not self._closed:
                now = dt_util.utcnow()
                unit = self._frame.battery(key)
                # The battery may already have stopped/reset its command at the goal.
                if unit is not None and unit.soc is not None and unit.soc >= goal:
                    # Let the native command finish; only the watchdog needs to stop
                    # a battery that fails to settle at its programmed target.
                    # _release rechecks fresh Self Consumption and stopped power
                    # to hand RS485 back directly, without activating Manual.
                    await self._wait(lambda: self._power_confirmed(key, after, charging=False),
                                     key, limit, at_target=True)
                    break
                control = self._value(controls.control, now)
                mode = self._value(controls.mode, now)
                if control == "off" or mode is not None and mode != "standby":
                    raise HomeAssistantError("RS485 override changed during charging")
                if not self._confirmed(controls.soc_target, goal, after):
                    raise HomeAssistantError("Native Charge to SOC target changed or went stale")
                power = self._value(controls.power, now)
                if power is not None and not self._confirmed(
                    controls.power, self.charge_w, power_after
                ):
                    raise HomeAssistantError("Forced charge power changed")
                if control is None or mode is None or power is None:
                    raise HomeAssistantError("The charging controls changed")
                if not self._charge_ceiling_is_set(key, limit):
                    raise HomeAssistantError("Native charge ceiling changed or went stale")
                self._check_ac_limit(key)
                if (
                    not self._may_continue(key)
                    or not self._power_confirmed(key, after, charging=True)
                    or unit is None
                    or unit.soc >= min(goal, self.target_soc)
                ):
                    break
                self._reports.clear()
                await self._wait_for_report()
        except _PauseTopUp:
            pass
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("Top-up command unconfirmed for %s: %s", key, str(err) or type(err).__name__)
            fault = True
        finally:
            self._charging_confirmed = False
            self._rollover_from = None
            try:
                if not self._closed and (requested or self.temporary_charge_limit is not None):
                    await self._release(key, controls)
                elif not requested:
                    self._owned = None
                    self._session_charge_w = None
                    self.native_target_soc = None
            except (HomeAssistantError, TimeoutError, _PauseTopUp) as err:
                await self._retry_release(key, err)
            finally:
                if fault and not self._blocked:
                    self._blocked = True
                    self._retry_after = dt_util.utcnow() + _STOP_BUFFER
                    self.status = "Top-up paused: charge limit or command unconfirmed; retrying"
                self._resume_after = dt_util.utcnow() + _STOP_BUFFER
                self._task = None
                self._changed()
