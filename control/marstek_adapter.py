"""Translate battery settings into verified Home Assistant service requests."""

from datetime import datetime
from typing import Any

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..const import DEFAULT_TOP_UP_POWER_W, TOP_UP_POWER
from ..models.battery import IDLE_W, UNIT_LIMIT_W, Battery, Setting, WorkMode
from ..models.readings import Reading
from ..settings import NUMBERS
from ..telemetry.entities import fresh_state
from ..telemetry.marstek import TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, top_up_soc_range

_SELF_CONSUMPTION_CHARGE_W = 2500


def self_consumption_charge_limit(unit: Battery | None) -> int | None:
    native = unit.capabilities.charge_w if unit is not None else None
    return native.below(_SELF_CONSUMPTION_CHARGE_W) if native is not None else None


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

    def read_discharge(self, key: str, now: datetime) -> Reading[float] | None:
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
        resetting_limit: bool = False,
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
            (controls.mode, "select_option", {"option": "standby"}),
        )
        invalid_command = "Unsupported or changed Marstek top-up binding"
        current = self._telemetry.top_up_controls().get(key)
        if (
            current is None
            or (current.control, current.mode, current.charge_limit)
            != (controls.control, controls.mode, controls.charge_limit)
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
            elif resetting_limit:
                value = data.get("value")
                permitted = (
                    type(value) is int
                    and value == self_consumption_charge_limit(unit)
                    and abs(unit.ac.value) <= IDLE_W
                )
            else:
                value = data.get("value")
                native = unit.capabilities.charge_w
                permitted = (
                    type(value) is int
                    and 0 < value <= charge_w
                    and native is not None and native.accepts(value)
                    and unit.ac.value >= -IDLE_W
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
