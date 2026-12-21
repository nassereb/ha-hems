"""Start and release one Marstek battery's native Charge to SOC override."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import MAX_TOP_UP_POWER_W
from ..models.battery import IDLE_W, Battery, Setting, WorkMode
from ..models.readings import Reading
from ..telemetry.entities import fresh_state
from ..telemetry.marstek import TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, top_up_soc_range
from .marstek_adapter import MarstekServiceAdapter

_WRITE_TIMEOUT = 15
_DRIVER_ECHO = timedelta(seconds=4)
_RELEASE_SETTLE = timedelta(seconds=2)

type WaitForReport = Callable[[Callable[[], bool]], Awaitable[None]]


class MarstekChargeSession:
    """Keep the original settings and confirmations for one battery until release."""

    def __init__(
        self, hass: HomeAssistant, telemetry: MarstekTelemetry, adapter: MarstekServiceAdapter,
        key: str, controls: TopUpControls, watts: int, read_battery: Callable[[], Battery | None],
    ) -> None:
        self.key = key
        self.watts = watts
        self._hass = hass
        self._telemetry = telemetry
        self._adapter = adapter
        self._controls = controls
        self._read_battery = read_battery
        self.override_requested = False
        self.target_soc: int | None = None
        self.temporary_limit: tuple[int, int] | None = None
        self._limit: int | None = None
        self._power_after: datetime | None = None
        self._target_after: datetime | None = None
        self._handover: Context | None = None

    @property
    def needs_release(self) -> bool:
        return self.override_requested or self.temporary_limit is not None

    def rebind(self, controls: TopUpControls) -> None:
        """Use refreshed bindings for the same battery on a release retry."""
        self._controls = controls

    def owns_mode_change(self, value: str | float, context: Context) -> bool:
        handover = self._handover
        return handover is not None and value == WorkMode.SELF and (
            context.id == handover.id or context.parent_id == handover.id
            or context.user_id is None and context.parent_id is None
        )

    def target_for_start(self, goal: float, soc: float) -> int:
        controls = self._controls
        now = dt_util.utcnow()
        if self._value(controls.mode, now) not in {"standby", "charge"}:
            raise HomeAssistantError("Unsupported force mode before charging")
        native = top_up_soc_range(self._hass, controls, now)
        target = native.below(goal) if native is not None else None
        if target is None or target <= soc:
            raise HomeAssistantError("A supported native Charge to SOC target is required")
        return target

    async def prepare_limit(self, wait: WaitForReport) -> None:
        unit = self._read_battery()
        previous = unit.max_charge_w if unit else None
        if previous is None or not 0 < previous <= MAX_TOP_UP_POWER_W or previous != int(previous):
            raise HomeAssistantError("Fresh native charge limit is required")
        limit = min(int(previous), self.watts)
        entity = self._controls.charge_limit
        if limit != previous:
            self.temporary_limit = int(previous), limit
            after = await self._write(entity, "set_value", value=limit)
            await wait(lambda: self._confirmed(entity, limit, after))
        elif not self._confirmed(entity, limit, dt_util.utcnow() - TOP_UP_MAX_AGE):
            raise HomeAssistantError("Native charge limit is unconfirmed")
        self._limit = limit

    async def start(self, target: int, wait: WaitForReport) -> None:
        controls = self._controls
        self.override_requested = True  # A timed-out write may have taken effect.
        control_after = await self._write(controls.control, "turn_on")
        # Clear any retained force command before waiting for a poll.
        standby_after = await self._write(controls.mode, "select_option", option="standby")
        await wait(lambda: (
            self._confirmed(controls.control, "on", control_after)
            and self._confirmed(controls.mode, "standby", standby_after)
            and self._idle(standby_after)
        ))
        self._power_after = await self._write(controls.power, "set_value", value=self.watts)
        await wait(lambda: self._confirmed(controls.power, self.watts, self._power_after))
        # Charge to SOC is the final command. Selecting Charge afterward would
        # replace the bounded target with ordinary forced charging.
        self.target_soc = target
        self._target_after = await self._write(controls.soc_target, "set_value", value=target, goal_soc=target)
        await wait(lambda: self._target_confirmed() and (
            self.charging() or self.at_target() and self.stopped()
        ))

    def at_target(self) -> bool:
        unit = self._read_battery()
        return (
            self.target_soc is not None and unit is not None
            and unit.soc is not None and unit.soc >= self.target_soc
        )

    def charging(self, after: datetime | None = None) -> bool:
        after = self._target_after if after is None else after
        ac = self._fresh_power(self._read_battery(), after)
        return ac is not None and -self.watts <= ac.value < -IDLE_W

    def stopped(self) -> bool:
        return self._idle(self._target_after)

    def check_limits(self) -> None:
        unit = self._read_battery()
        if unit and unit.ac and unit.ac.value < -self.watts:
            raise HomeAssistantError("Observed charging exceeded the top-up power limit")
        if self._limit is not None and not self._confirmed(
            self._controls.charge_limit, self._limit, dt_util.utcnow() - TOP_UP_MAX_AGE,
        ):
            raise HomeAssistantError("Native charge ceiling changed or went stale")

    def check_active(self) -> None:
        controls = self._controls
        now = dt_util.utcnow()
        control, mode = self._value(controls.control, now), self._value(controls.mode, now)
        if control == "off" or mode is not None and mode != "standby":
            raise HomeAssistantError("RS485 override changed during charging")
        if not self._target_confirmed():
            raise HomeAssistantError("Native Charge to SOC target changed or went stale")
        power = self._value(controls.power, now)
        if power is not None and not self._confirmed(controls.power, self.watts, self._power_after):
            raise HomeAssistantError("Forced charge power changed")
        if control is None or mode is None or power is None:
            raise HomeAssistantError("The charging controls changed")
        self.check_limits()

    def _target_confirmed(self) -> bool:
        return self._confirmed(self._controls.soc_target, self.target_soc, self._target_after)

    async def release(self, wait: WaitForReport, report_limit_conflict: Callable[[float], Awaitable[None]]) -> None:
        control = self._controls.control
        mode = self._telemetry.control_entity(self.key, Setting.MODE)
        now = dt_util.utcnow()
        fresh_after = now - TOP_UP_MAX_AGE

        def stopped_in_self(after: datetime) -> bool:
            return self._confirmed(mode, WorkMode.SELF.value, after) and self._idle(after)

        # A completed native charge can go straight to RS485 Off.
        if not stopped_in_self(fresh_after) and self._value(control, now) != "off":
            try:
                await self._standby(wait)
            except (HomeAssistantError, TimeoutError):
                pass  # Still attempt the direct stop.

        def released() -> bool:
            return self._confirmed(control, "off", after) and stopped_in_self(after)

        try:
            try:
                after = await self._turn_off(wait)
            except (HomeAssistantError, TimeoutError):
                # Some firmware requires reasserting Self Consumption before Off.
                await self._standby(wait)
                await self._restore_self_consumption(wait)
                after = await self._turn_off(wait)
            unit = self._read_battery()
            if unit is not None and unit.mode is WorkMode.MANUAL:
                after = max(after, await self._restore_self_consumption(wait))
            await wait(released)
        finally:
            self._handover = None
        if self.temporary_limit is not None:
            previous, temporary = self.temporary_limit
            entity = self._controls.charge_limit
            value = self._value(entity, dt_util.utcnow())
            try:
                watts = float(value) if value is not None else None
            except ValueError as err:
                raise HomeAssistantError("Invalid charge limit readback") from err
            if watts == temporary:
                cap_after = await self._write(entity, "set_value", value=previous, restore_from=temporary)
                await wait(lambda: self._confirmed(entity, previous, cap_after) and released())
            elif watts is None or not 0 <= watts <= MAX_TOP_UP_POWER_W:
                raise HomeAssistantError("Charge limit readback is missing or invalid")
            elif watts != previous:
                await report_limit_conflict(watts)
        # Charging must still be stopped after restoring the cap or reporting a conflict.
        await wait(released)
        self.temporary_limit = None

    async def _standby(self, wait: WaitForReport) -> None:
        mode = self._controls.mode
        after = await self._write(mode, "select_option", option="standby")
        await wait(lambda: self._confirmed(mode, "standby", after) and self._idle(after, require_self=False))

    async def _turn_off(self, wait: WaitForReport) -> datetime:
        control = self._controls.control
        after = await self._write(control, "turn_off") + _RELEASE_SETTLE
        await wait(lambda: self._confirmed(control, "off", after))
        return after

    async def _restore_self_consumption(self, wait: WaitForReport) -> datetime:
        entity = self._telemetry.control_entity(self.key, Setting.MODE)
        if entity is None:
            raise HomeAssistantError("Verified Marstek work mode binding changed")
        self._handover = Context()
        after = await self._write(
            entity, "select_option", option=WorkMode.SELF.value, handover_context=self._handover,
        )
        await wait(lambda: self._confirmed(entity, WorkMode.SELF.value, after))
        return after

    async def _write(self, entity: str, service: str, **data) -> datetime:
        async with asyncio.timeout(_WRITE_TIMEOUT):
            await self._adapter.write_top_up(
                self.key, self._controls, entity, service, charge_w=self.watts, **data,
            )
        return dt_util.utcnow() + _DRIVER_ECHO

    def _value(self, entity: str, now: datetime) -> str | None:
        state = fresh_state(self._hass, entity, now, TOP_UP_MAX_AGE)
        return state.state if state is not None else None

    def _confirmed(
        self, entity: str | None, expected: str | int | None, after: datetime | None,
    ) -> bool:
        state = fresh_state(self._hass, entity, dt_util.utcnow(), TOP_UP_MAX_AGE)
        if state is None or after is None or state.last_reported <= after:
            return False
        if isinstance(expected, str):
            return state.state == expected
        try:
            return float(state.state) == expected
        except ValueError:
            return False

    def _fresh_power(self, unit: Battery | None, after: datetime | None) -> Reading[float] | None:
        ac = unit.ac if unit is not None else None
        if ac and after and ac.reported_at > after and ac.is_fresh(dt_util.utcnow(), TOP_UP_MAX_AGE):
            return ac
        return None

    def _idle(self, after: datetime | None, *, require_self: bool = True) -> bool:
        unit = self._read_battery()
        if unit is None or require_self and unit.mode is not WorkMode.SELF:
            return False
        ac = self._fresh_power(unit, after)
        return ac is not None and abs(ac.value) <= IDLE_W
