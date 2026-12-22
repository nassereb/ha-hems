"""Start and release forcible charging on one Marstek battery."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..models.battery import IDLE_W, Battery, Setting, WorkMode
from ..models.readings import Reading
from ..telemetry.entities import fresh_state
from ..telemetry.marstek import TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, forcible_charge_power
from .marstek_adapter import MarstekServiceAdapter

_WRITE_TIMEOUT = 15
_DRIVER_ECHO = timedelta(seconds=4)
_RELEASE_SETTLE = timedelta(seconds=2)

type WaitForReport = Callable[[Callable[[], bool]], Awaitable[None]]


class MarstekChargeSession:
    """Control one battery's charge until it returns to Self Consumption."""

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
        self.needs_release = False
        self._setpoint: int | None = None
        self._charge_after: datetime | None = None
        self._handover: Context | None = None

    def rebind(self, controls: TopUpControls) -> None:
        """Use refreshed bindings for the same battery on a release retry."""
        self._controls = controls

    def owns_mode_change(self, value: str | float, context: Context) -> bool:
        handover = self._handover
        return handover is not None and value == WorkMode.SELF and (
            context.id == handover.id or context.parent_id == handover.id
            or context.user_id is None and context.parent_id is None
        )

    async def start(self, wait: WaitForReport) -> None:
        controls = self._controls
        now = dt_util.utcnow()
        if self._value(controls.mode, now) not in {"standby", "charge"}:
            raise HomeAssistantError("Unsupported force mode before charging")
        setpoint = forcible_charge_power(self._hass, controls, self.watts)
        if controls.power is None or not setpoint:
            raise HomeAssistantError("Forcible Charge Power is unavailable or outside its supported range")
        self.needs_release = True
        control_after = await self._write(controls.control, "turn_on")
        # Clear any retained force command before waiting for a poll.
        standby_after = await self._write(controls.mode, "select_option", option="standby")
        await wait(lambda: (
            self._confirmed(controls.control, "on", control_after)
            and self._confirmed(controls.mode, "standby", standby_after)
            and self._idle(standby_after)
        ))
        power_after = await self._write(controls.power, "set_value", value=setpoint)
        await wait(lambda: self._confirmed(controls.power, setpoint, power_after))
        self._setpoint = setpoint
        self._charge_after = await self._write(controls.mode, "select_option", option="charge")
        await wait(lambda: self._confirmed(controls.mode, "charge", self._charge_after) and self.charging())

    def charging(self, after: datetime | None = None) -> bool:
        after = self._charge_after if after is None else after
        ac = self._fresh_power(self._read_battery(), after)
        return ac is not None and -self.watts <= ac.value < -IDLE_W

    def check_power(self) -> None:
        unit = self._read_battery()
        if unit and unit.ac and unit.ac.value < -(self._setpoint or self.watts):
            raise HomeAssistantError("Observed charging exceeded the top-up power limit")

    def check_active(self) -> None:
        controls = self._controls
        now = dt_util.utcnow()
        control, mode = self._value(controls.control, now), self._value(controls.mode, now)
        if control != "on" or mode != "charge":
            raise HomeAssistantError("The charging controls changed")
        if not self._confirmed(controls.power, self._setpoint, now - TOP_UP_MAX_AGE):
            raise HomeAssistantError("Forcible Charge Power changed or went stale")
        self.check_power()

    async def release(self, wait: WaitForReport) -> None:
        self.needs_release = True
        controls = self._controls
        mode = self._telemetry.control_entity(self.key, Setting.MODE)
        rs485_active = self._value(controls.control, dt_util.utcnow()) != "off"
        unit = self._read_battery()
        try:
            try:
                if rs485_active:
                    standby_after = await self._write(controls.mode, "select_option", option="standby")
                    await wait(lambda: self._confirmed(controls.mode, "standby", standby_after)
                               and self._idle(standby_after, require_self=False))
                if mode is not None and (rs485_active or unit is not None and unit.mode is WorkMode.MANUAL):
                    self._handover = Context()
                    mode_after = await self._write(
                        mode, "select_option", option=WorkMode.SELF.value, handover_context=self._handover,
                    )
                    await wait(lambda: self._confirmed(mode, WorkMode.SELF.value, mode_after))
            except (HomeAssistantError, TimeoutError):
                pass  # Send Off even if preparing the handoff failed.
            after = await self._write(controls.control, "turn_off") + _RELEASE_SETTLE
            await wait(lambda: (
                self._confirmed(controls.control, "off", after)
                and self._confirmed(mode, WorkMode.SELF.value, after)
                and self._idle(after)
            ))
        finally:
            self._handover = None
        self.needs_release = False

    async def stop_on_shutdown(self) -> None:
        try:
            await self._write(self._controls.mode, "select_option", option="standby")
        finally:
            await self._write(self._controls.control, "turn_off")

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
