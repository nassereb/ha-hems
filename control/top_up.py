"""Supervise charging through Marstek's native SOC target.

Charges one battery per balancing step within the requested deadline, then verifies
the return to Self Consumption. Failed releases retain ownership and retry.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..models.battery import IDLE_W, Battery, WorkMode
from ..models.charging import ChargeActivity, ChargeRequest
from ..const import (
    DEFAULT_TOP_UP_POWER_W, DEFAULT_TOP_UP_TARGET_SOC,
    TOP_UP_POWER, TOP_UP_TARGET,
)
from ..settings import NUMBERS
from ..telemetry.entities import fresh_state
from ..telemetry.marstek import TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, top_up_soc_range
from .marstek_adapter import MarstekServiceAdapter
from .marstek_charge import MarstekChargeSession

STEP_SOC = 5
AWAITING_CHARGE_REQUEST = "Waiting for a charge request"
_STOP_BUFFER = timedelta(seconds=30)
_WRITE_TIMEOUT = 15
_READ_TIMEOUT = 35
_RETRY_DELAYS = (30, 60, 120, 300)
_RELEASE_ALERT_THRESHOLD = 3
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TopUpFrame:
    """Battery reports and the current charge request, if any."""

    now: datetime
    batteries: tuple[Battery, ...]
    native_busy: bool
    request: ChargeRequest | None

    def battery(self, key: str) -> Battery | None:
        return next((unit for unit in self.batteries if unit.key == key), None)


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


class TopUpController:
    """Own a charging step from native target setup through verified release.

    Watches power, SOC and the request deadline. Recovery reserves the battery
    until handoff is confirmed.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        telemetry: MarstekTelemetry,
        adapter: MarstekServiceAdapter,
        changed: Callable[[], None],
        *,
        charge_w: int = DEFAULT_TOP_UP_POWER_W,
        target_soc: int = DEFAULT_TOP_UP_TARGET_SOC,
    ) -> None:
        self._hass = hass
        self._telemetry = telemetry
        self._adapter = adapter
        self._changed = changed
        self._configured_charge_w = NUMBERS[TOP_UP_POWER].validate(charge_w)
        self._target_soc = NUMBERS[TOP_UP_TARGET].validate(target_soc)
        self._session: MarstekChargeSession | None = None
        self._bindings: dict[str, TopUpControls] = {}
        self._frame: TopUpFrame | None = None
        self._charging_confirmed = False
        self._reports = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._retry_after: datetime | None = None
        self._release_failures = 0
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
        return self._session.watts if self._session is not None else self._configured_charge_w

    @property
    def native_target_soc(self) -> int | None:
        return self._session.target_soc if self._session is not None else None

    @property
    def target_soc(self) -> int:
        return self._target_soc

    def configure(self, charge_w: int, *, target_soc: int | None = None) -> None:
        """Keep step power stable; a lower target can stop charging immediately."""
        power = NUMBERS[TOP_UP_POWER].validate(charge_w)
        target = self._target_soc if target_soc is None else NUMBERS[TOP_UP_TARGET].validate(target_soc)
        if target < self._target_soc and self._frame is not None and self._frame.request is not None:
            request = replace(self._frame.request, target_soc=min(target, self._frame.request.target_soc))
            self._frame = replace(self._frame, request=request)
        self._configured_charge_w = power
        self._target_soc = target
        self._reports.set()  # Wake the charging loop even if no sensor has changed.

    @property
    def engaged(self) -> bool:
        """Retain ownership throughout charging and the verified RS485 handoff."""
        return self._task is not None or self._session is not None

    @property
    def owned_battery_key(self) -> str | None:
        """Keep discharge commands away from this unit until release is verified."""
        return self._session.key if self._session is not None else None

    @property
    def battery(self) -> str | None:
        return self._telemetry.names.get(self.owned_battery_key)

    def activity(self, batteries: tuple[Battery, ...], *, available: bool) -> ChargeActivity:
        unit = next((unit for unit in batteries if unit.key == self.owned_battery_key), None)
        return ChargeActivity(
            self.charge_w, unit.ac if unit is not None else None, self._charging_confirmed, available,
        )

    def _value(self, entity: str, now: datetime) -> str | None:
        if (state := fresh_state(self._hass, entity, now, TOP_UP_MAX_AGE)) is not None:
            return state.state
        return None

    def _complete_bindings(self) -> dict[str, TopUpControls] | None:
        bindings = self._telemetry.top_up_controls()
        if bindings and bindings.keys() == self._telemetry.names.keys():
            return bindings
        return None

    def enable(self) -> None:
        if self.enabled:
            return
        if not self._telemetry.names:
            raise HomeAssistantError("Configure a Marstek battery in HEMS first")
        bindings = self._complete_bindings()
        if bindings is None:
            raise HomeAssistantError("Enable the required RS485 charging entities on each configured battery")
        if self._closed:
            raise HomeAssistantError("HEMS is shutting down")
        self._bindings = bindings
        # Rearming must not erase a pending release or its retry delay.
        self.enabled = True
        if self._retry_after is None:
            self.status = AWAITING_CHARGE_REQUEST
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
        session = self._session
        return (
            session is not None and key == session.key
            and session.temporary_limit is not None and value in session.temporary_limit
        )

    def owns_mode_change(self, key: str, value: str | float, context: Context) -> bool:
        session = self._session
        return session is not None and key == session.key and session.owns_mode_change(value, context)

    def _read_battery(self, key: str) -> Battery | None:
        return self._frame.battery(key) if self._frame is not None else None

    def _new_session(self, key: str, watts: int) -> MarstekChargeSession:
        return MarstekChargeSession(
            self._hass, self._telemetry, self._adapter, key, self._bindings[key], watts,
            partial(self._read_battery, key),
        )

    def observe(self, frame: TopUpFrame) -> None:
        self._frame = frame
        self._reports.set()
        if self._closed or self._task:
            return
        if self._retry_after is not None and frame.now < self._retry_after:
            return
        if not self.enabled and self._session is None:
            return
        if self._session is None and any(b.soc_target is None for b in self._bindings.values()):
            # An entity enabled after HEMS startup can become ready without a toggle.
            if (bindings := self._complete_bindings()) is not None:
                self._bindings = bindings
        # Taking control is explicit: when On, stop an existing override rather than
        # rejecting enable or assuming its power/mode already matches a HEMS charge.
        overrides = {key: self._value(b.control, frame.now) for key, b in self._bindings.items()}
        recovery = self.owned_battery_key or next(
            (key for key, value in overrides.items() if value == "on"), None
        )
        if recovery is not None:
            if frame.native_busy:
                self.status = "Waiting for battery control to settle"
                return
            if self._session is None:
                self._session = self._new_session(recovery, self._configured_charge_w)
            else:
                self._session.rebind(self._bindings[recovery])
            self._task = self._hass.async_create_background_task(
                self._run(self._session), "HEMS reconcile top-up"
            )
            return
        self._retry_after = None
        if any(value != "off" for value in overrides.values()):
            self.status = "Waiting for RS485 readings"
            return
        if any(b.soc_target is None for b in self._bindings.values()):
            self.status = "Waiting for Marstek Charge to SOC; enable it on each battery"
            return
        request = frame.request
        target_soc = self._active_target()
        if self._matches_bindings(frame) and all(
            unit.soc is not None and target_soc <= unit.soc <= 100 for unit in frame.batteries
        ):
            self.status = f"All batteries at or above {target_soc}%"
            return
        if request is None or request.deadline(frame.now, starting=True) is None:
            self.status = AWAITING_CHARGE_REQUEST
            return

        choice = next_battery(frame.batteries, target_soc)
        if (
            choice is None
            or not self._fleet_idle(frame)
            or self._resume_after is not None and frame.now < self._resume_after
        ):
            self.status = "Waiting for batteries to be idle"
            return

        key, goal = choice
        native = top_up_soc_range(self._hass, self._bindings[key], frame.now)
        if native is None:
            self.status = "Waiting for Marstek Charge to SOC; enable it on each battery"
            return
        target = native.below(goal)
        if target is None or target <= frame.battery(key).soc:
            self.status = "Top-up target is outside the battery's Charge to SOC range"
            return
        self._session = self._new_session(key, request.power_w)
        self.status = "Starting top-up"
        self._task = self._hass.async_create_background_task(
            self._run(self._session, target), "HEMS off-peak battery top-up"
        )

    def _matches_bindings(self, frame: TopUpFrame) -> bool:
        return bool(self._bindings) and self._bindings.keys() == {unit.key for unit in frame.batteries}

    def _fleet_idle(self, frame: TopUpFrame, charging: str | None = None) -> bool:
        return self._matches_bindings(frame) and all(
            (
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

    def _may_continue(self, key: str | None = None, *, at_target: bool = False) -> bool:
        frame = self._frame
        now = dt_util.utcnow()
        if (
            frame is None or frame.request is None
            or not self.enabled
            or self._closed
            or frame.request.power_w != self.charge_w
            or not self._fleet_idle(frame, key)
        ):
            return False
        unit = frame.battery(key) if key else None
        target = frame.request.target_soc
        if not at_target and unit is not None and unit.soc is not None and unit.soc >= target:
            return False
        native_target = self.native_target_soc
        if native_target is not None and native_target > target:
            return False  # Replace a higher native target before allowing further charging.
        session = self._session
        confirmed = (
            self._charging_confirmed and native_target is not None and session is not None
            and key == session.key and session.charging(now - TOP_UP_MAX_AGE)
        )
        return frame.request.deadline(now, starting=key is None, confirmed=confirmed) is not None

    def _active_target(self) -> int:
        request = self._frame.request if self._frame is not None else None
        return request.target_soc if request is not None else self.target_soc

    async def _wait_for_report(self, *, timed: bool = True) -> None:
        """Wake at the command deadline even if telemetry stops arriving."""
        self._reports.clear()
        if not timed:
            await self._reports.wait()
            return
        now = dt_util.utcnow()
        request = self._frame.request
        deadline = request.deadline(now, starting=False, confirmed=True) if request is not None else None
        if deadline is not None:
            try:
                await asyncio.wait_for(self._reports.wait(), max(0.001, (deadline - now).total_seconds()))
            except TimeoutError:
                pass

    async def _wait(
        self, check: Callable[[], bool], *, session: MarstekChargeSession | None = None,
        at_target: bool = False,
    ) -> None:
        async with asyncio.timeout(_READ_TIMEOUT):
            while True:
                if session is not None:
                    session.check_limits()
                if self._closed or (
                    session is not None and not self._may_continue(session.key, at_target=at_target)
                ):
                    raise _PauseTopUp
                if check():
                    return
                await self._wait_for_report(timed=session is not None and self._charging_confirmed)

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
        self.status = f"Could not confirm charging stopped; retrying in {delay}s"
        _LOGGER.warning("Top-up release unconfirmed for %s (%s); retrying in %ss",
                        key, type(err).__name__, delay)
        if self._release_failures == _RELEASE_ALERT_THRESHOLD:
            name = self._telemetry.names.get(key, key)
            await self._notification(key, f"Could not confirm charging stopped on {name}. "
                                     "Check RS485 and battery settings. HEMS is retrying "
                                     "automatically and will not charge another battery meanwhile.")

    async def _report_limit_conflict(self, key: str, watts: float) -> None:
        _LOGGER.warning("Preserving charge limit changed outside HEMS for %s: %s W", key, watts)
        await self._notification(key, "A charge-power limit was changed outside HEMS "
                                 f"on {self._telemetry.names.get(key, key)}. "
                                 f"The newer {watts:g} W setting was preserved.", conflict=True)

    async def _release(self, session: MarstekChargeSession) -> None:
        self.status = "Releasing RS485 control"
        self._changed()
        await session.release(self._wait, partial(self._report_limit_conflict, session.key))
        self._session = None
        self._retry_after = None
        alerted = self._release_failures >= _RELEASE_ALERT_THRESHOLD
        self._release_failures = 0
        if alerted:
            await self._notification(session.key, None)
        self.status = "Waiting for the next top-up" if self.enabled else "Off"

    async def _charge(self, session: MarstekChargeSession, goal: float) -> None:
        unit = self._read_battery(session.key)
        goal = min(goal, self._active_target())
        if not self._may_continue() or unit is None or unit.soc is None or unit.soc >= goal:
            return
        target = session.target_for_start(goal, unit.soc)
        wait = partial(self._wait, session=session)
        await session.prepare_limit(wait)
        if not self._may_continue():
            return
        await session.start(target, wait)
        self._charging_confirmed = True
        self.status = "Charging"
        self._changed()
        while not self._closed:
            if session.at_target():
                await wait(session.stopped, at_target=True)
                break
            session.check_active()
            if not self._may_continue(session.key) or not session.charging():
                break
            await self._wait_for_report()

    async def _run(self, session: MarstekChargeSession, goal: float | None = None) -> None:
        """Run a charge or recover an existing override, then finish the handoff."""
        fault = False
        try:
            if goal is not None:
                await self._charge(session, goal)
        except _PauseTopUp:
            pass
        except (HomeAssistantError, TimeoutError) as err:
            _LOGGER.warning("Top-up command unconfirmed for %s: %s", session.key, str(err) or type(err).__name__)
            fault = True
        finally:
            self._charging_confirmed = False
            try:
                if goal is None or not self._closed and session.needs_release:
                    await self._release(session)
                elif not session.override_requested:
                    self._session = None
            except (HomeAssistantError, TimeoutError, _PauseTopUp) as err:
                await self._retry_release(session.key, err)
            finally:
                if goal is not None or self._session is None:
                    self._resume_after = dt_util.utcnow() + _STOP_BUFFER
                if fault and self._retry_after is None:
                    self._retry_after = self._resume_after
                    self.status = "Top-up paused: charge limit or command unconfirmed; retrying"
                self._task = None
                self._changed()
