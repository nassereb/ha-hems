"""Send authorized Marstek settings through Home Assistant and verify readbacks.

The executor serializes discharge writes and uses fresh device readings to
confirm them and recover from interruptions.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    IDLE_W,
    UNIT_LIMIT_W,
    Battery,
    DischargeCommand,
    FleetSnapshot,
    Setting,
    WorkMode,
)
from ..telemetry.entities import fresh_state
from ..telemetry.marstek import (
    TOP_UP_MAX_AGE,
    MarstekTelemetry,
    NativeSettingChange,
    TopUpControls,
    top_up_soc_range,
)
from ..const import DEFAULT_TOP_UP_POWER_W, MAX_TOP_UP_POWER_W, TOP_UP_POWER
from ..settings import NUMBERS

_LOGGER = logging.getLogger(__name__)
_WRITE_TIMEOUT = 15
_READ_TIMEOUT = 35
_DRIVER_ECHO = timedelta(seconds=4)
_DWELL = timedelta(seconds=30)


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    if (
        context is None
        or context.user_id is None
        or context.parent_id is not None
        or (user := await hass.auth.async_get_user(context.user_id)) is None
        or not user.is_admin
    ):
        raise HomeAssistantError(
            "Native control requires a direct Home Assistant administrator action"
        )


class MarstekServiceAdapter:
    """Translate validated battery changes into existing HA entity services.

    Rechecks entity bindings and allowed values for ordinary control, native SOC
    charging and the Self Consumption handoff; does not write raw registers.
    """

    def __init__(self, hass: HomeAssistant, telemetry: MarstekTelemetry) -> None:
        self._hass = hass
        self._telemetry = telemetry

    def discharge_entity(self, key: str) -> str | None:
        entity = self._telemetry.control_entity(key, Setting.DISCHARGE_W)
        if entity and entity.startswith("number.") and self._hass.services.has_service("number", "set_value"):
            return entity
        return None

    def read_battery(self, key: str, now: datetime) -> Battery | None:
        return self._telemetry.battery(key, now)

    def read_discharge(self, key: str, now: datetime):
        return self._telemetry.discharge_readback(key, now)

    async def write_discharge(self, key: str, watts: int, entity: str, context: Context) -> None:
        if not entity or self.discharge_entity(key) != entity:
            raise HomeAssistantError("Verified Marstek entity binding changed")
        if type(watts) is not int or not 0 <= watts <= UNIT_LIMIT_W:
            raise HomeAssistantError("Unsupported native Marstek discharge cap")
        await self._hass.services.async_call(
            "number", "set_value", {"entity_id": entity, "value": watts},
            blocking=True, context=context,
        )

    async def write_top_up(
        self,
        key: str,
        controls: TopUpControls,
        entity: str,
        service: str,
        *,
        charge_w: int = DEFAULT_TOP_UP_POWER_W,
        restore_from: int | None = None,
        handover_context: Context | None = None,
        goal_soc: int | None = None,
        **data: Any,
    ) -> None:
        """Only the validated top-up charge override may use these force controls."""
        try:
            charge_w = NUMBERS[TOP_UP_POWER].validate(charge_w)
        except (ValueError, TypeError) as err:
            raise HomeAssistantError("Invalid top-up charging power") from err
        allowed = (
            (controls.control, "turn_on", {}),
            (controls.control, "turn_off", {}),
            (controls.power, "set_value", {"value": charge_w}),
            (controls.mode, "select_option", {"option": "standby"}),
        )
        invalid_command = "Unsupported or changed Marstek top-up binding"
        current = self._telemetry.top_up_controls().get(key)
        if (
            current is None
            or (current.control, current.power, current.mode, current.charge_limit)
            != (controls.control, controls.power, controls.mode, controls.charge_limit)
            or entity == controls.soc_target and current.soc_target != controls.soc_target
        ):
            raise HomeAssistantError(invalid_command)

        handover = handover_context is not None
        if handover or (entity, service, data) not in allowed:
            soc_write = entity == controls.soc_target and service == "set_value"
            limit_write = entity == controls.charge_limit and service == "set_value"
            if not (handover or soc_write or limit_write):
                raise HomeAssistantError(invalid_command)
            now = dt_util.utcnow()
            unit = self._telemetry.battery(key, now)
            if unit is None or unit.ac is None or not unit.ac.is_fresh(now, TOP_UP_MAX_AGE):
                raise HomeAssistantError(invalid_command)

            if handover or soc_write:
                force = fresh_state(self._hass, controls.mode, now, TOP_UP_MAX_AGE)
                if (
                    force is None or force.state != "standby"
                    or not -IDLE_W <= unit.ac.value <= IDLE_W or unit.max_discharge_w != 0
                ):
                    raise HomeAssistantError(invalid_command)
            if not handover:
                rs485 = fresh_state(self._hass, controls.control, now, TOP_UP_MAX_AGE)
                if unit.mode is not WorkMode.SELF or rs485 is None or rs485.state != (
                    "on" if soc_write else "off"
                ):
                    raise HomeAssistantError(invalid_command)

            if handover:
                mode_entity = self._telemetry.control_entity(key, Setting.MODE)
                mode = fresh_state(self._hass, mode_entity, now, TOP_UP_MAX_AGE)
                # Some firmware needs an explicit Self Consumption write to release RS485.
                permitted = (
                    entity == mode_entity and service == "select_option"
                    and unit.mode in {WorkMode.SELF, WorkMode.MANUAL}
                    and mode is not None and mode.state == unit.mode.value
                    and data == {"option": WorkMode.SELF.value}
                )
            elif soc_write:
                native = top_up_soc_range(self._hass, controls, now)
                permitted = (
                    type(goal_soc) is int and 10 <= goal_soc <= 100
                    and data == {"value": goal_soc} and type(data.get("value")) is int
                    and native is not None and native.accepts(goal_soc)
                    and unit.soc is not None and unit.soc < goal_soc
                    and unit.max_charge_w is not None and 0 < unit.max_charge_w <= charge_w
                )
            else:
                value = data.get("value")
                permitted = (
                    type(value) is int
                    and unit.ac.value >= -IDLE_W
                    and unit.capabilities.charge_w is not None
                    and unit.capabilities.charge_w.accepts(value)
                    and (
                        0 < value <= charge_w and restore_from is None
                        or restore_from == charge_w and unit.max_charge_w == restore_from
                        and charge_w < value <= MAX_TOP_UP_POWER_W
                    )
                )
            if not permitted:
                raise HomeAssistantError(invalid_command)

        domain = entity.split(".", 1)[0]
        await self._hass.services.async_call(
            domain,
            service,
            {"entity_id": entity, **data},
            blocking=True,
            context=handover_context or Context(),
        )


class NativeExecutor:
    """Confirm one discharge write at a time and replan from live readbacks."""

    def __init__(
        self,
        hass: HomeAssistant,
        adapter: MarstekServiceAdapter,
        frame: Callable[[datetime], FleetSnapshot],
        candidate: Callable[[FleetSnapshot], DischargeCommand | None],
        changed: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._adapter = adapter
        self._frame = frame
        self._candidate = candidate
        self._changed = changed
        self.armed: set[str] = set()
        self.owned_capacity: set[str] = set()
        self.last_confirmed_w: dict[str, int] = {}
        self.discharge_request: DischargeCommand | None = None
        self._task: asyncio.Task | None = None
        # A reload can leave a recent driver echo from the previous executor.
        self._read_after = dt_util.utcnow() + _DRIVER_ECHO
        self._settle_until = self._read_after
        self._context: Context | None = None
        self._closed = False

    @property
    def active(self) -> bool:
        return bool(self.armed)

    @property
    def waiting_for_readbacks(self) -> bool:
        return dt_util.utcnow() < self._read_after

    @property
    def busy(self) -> bool:
        return self._task is not None or self.waiting_for_readbacks

    def arm(self, key: str) -> None:
        if self._closed or self._task is not None:
            raise HomeAssistantError("Battery control is busy")
        now = dt_util.utcnow()
        unit = self._adapter.read_battery(key, now)
        if unit is None or unit.ac is None or not unit.ac.is_fresh(now, TOP_UP_MAX_AGE):
            raise HomeAssistantError("Fresh battery power readings are required")
        if unit.mode is not WorkMode.SELF:
            raise HomeAssistantError("Unit must already be in native Self Consumption")
        if not unit.discharge_ready:
            raise HomeAssistantError("Fresh SOC and a native discharge setting supporting 0 W are required")
        if self._adapter.discharge_entity(key) is None:
            raise HomeAssistantError("Native Marstek discharge setting or HA service is unavailable")
        self.armed.add(key)
        self._changed()

    def disarm(self, key: str) -> None:
        self.armed.discard(key)
        self.owned_capacity.discard(key)
        self._changed()

    def observed_change(self, change: NativeSettingChange, context: Context) -> bool:
        """Attribute Home Assistant events to the write in flight for diagnostics."""
        command = self.discharge_request
        return (
            command is not None
            and self._context is not None
            and command.battery == change.battery
            and change.setting == Setting.DISCHARGE_W
            and command.watts == change.current
            and (context.id == self._context.id or context.parent_id == self._context.id)
        )

    def prepare(self, s: FleetSnapshot) -> bool:
        """Refresh peak ownership before deciding whether to queue a write."""
        if self._closed or self.busy or not self.active:
            return False
        for b in s.batteries:
            if (
                b.key in self.owned_capacity
                and b.max_discharge_w is not None
                and b.max_discharge_w != self.last_confirmed_w[b.key]
            ):
                self.owned_capacity.discard(b.key)
        return True

    def schedule(self, s: FleetSnapshot, command: DischargeCommand) -> None:
        if s.now < self._settle_until and command.watts != 0:
            return
        key = command.battery
        unit = next((b for b in s.batteries if b.key == key), None)
        entity = self._adapter.discharge_entity(key)
        if (
            unit is None or key not in self.armed or entity is None
            or unit.max_discharge_w is None or unit.max_discharge_w == command.watts
        ):
            return
        self.discharge_request = command
        self._task = self._hass.async_create_background_task(
            self._execute(command, unit.max_discharge_w, entity), "HEMS native Marstek command"
        )

    async def _execute(self, command: DischargeCommand, before: float, entity: str) -> None:
        key, watts = command.battery, command.watts
        attempted = False
        try:
            # Home Assistant starts tasks eagerly. Let schedule() store the task
            # and HEMS publish the household assessment before running the prechecks.
            await asyncio.sleep(0)
            now = dt_util.utcnow()
            s = self._frame(now)
            unit = next((b for b in s.batteries if b.key == key), None)
            old = self._adapter.read_discharge(key, now)
            if (
                self._closed or self._hass.is_stopping or key not in self.armed
                or unit is None or unit.ac is None or unit.ac.reported_at <= self._read_after
                or old is None or old.reported_at <= self._read_after or old.value != before
                or self._candidate(s) != command
            ):
                return

            attempted = True
            self._context = Context()
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._adapter.write_discharge(key, watts, entity, self._context)
            after = dt_util.utcnow() + _DRIVER_ECHO
            async with asyncio.timeout(_READ_TIMEOUT):
                while True:
                    now = dt_util.utcnow()
                    unit = self._adapter.read_battery(key, now)
                    read = self._adapter.read_discharge(key, now)
                    if (
                        unit is None or unit.ac is None or unit.mode is not WorkMode.SELF
                        or read is None or self._adapter.discharge_entity(key) != entity
                    ):
                        raise HomeAssistantError("Native readback lost or control changed")
                    if read.reported_at > after and unit.ac.reported_at > after:
                        if read.value != watts:
                            raise HomeAssistantError("Settled device readback disagrees")
                        if unit.max_discharge_w == watts and unit.ac.value <= watts + DISCHARGE_STOP_TOLERANCE_W:
                            break
                    await asyncio.sleep(0.5)

            self.last_confirmed_w[key] = watts
            if key in self.armed and command.peak and watts > 0:
                self.owned_capacity.add(key)
            else:
                self.owned_capacity.discard(key)
        except Exception as err:
            self.owned_capacity.discard(key)
            self._read_after = dt_util.utcnow() + _DWELL
            _LOGGER.warning("Native Marstek limit unconfirmed (%s); waiting for fresh readings",
                            str(err) or type(err).__name__)
        finally:
            self.discharge_request = self._task = self._context = None
            if attempted:
                self._settle_until = dt_util.utcnow() + _DWELL
                self._changed()

    def close(self) -> None:
        self._closed = True
        self.armed.clear()
        if self._task is not None:
            self._task.cancel()

    async def async_close(self) -> None:
        task = self._task
        self.close()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
