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
from ..telemetry.entities import fresh_state, read_number
from ..telemetry.marstek import TOP_UP_MAX_AGE, MarstekTelemetry, TopUpControls, forcible_charge_power


class MarstekServiceAdapter:
    """Translate validated battery changes into existing HA entity services.

    Rechecks entity bindings and allowed values for ordinary control, forcible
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
        handover_context: Context | None = None,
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
            or (current.control, current.mode) != (controls.control, controls.mode)
        ):
            raise HomeAssistantError(invalid_command)

        handover = handover_context is not None
        if handover or (entity, service, data) not in allowed:
            set_power = controls.power is not None and (entity, service) == (controls.power, "set_value")
            start_charge = (entity, service, data) == (controls.mode, "select_option", {"option": "charge"})
            if not (handover or set_power or start_charge):
                raise HomeAssistantError(invalid_command)
            now = dt_util.utcnow()
            unit = self._telemetry.battery(key, now)
            force = fresh_state(self._hass, controls.mode, now, TOP_UP_MAX_AGE)
            if (
                unit is None or unit.ac is None or not unit.ac.is_fresh(now, TOP_UP_MAX_AGE)
                or abs(unit.ac.value) > IDLE_W or unit.max_discharge_w != 0
                or force is None or force.state != "standby"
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
            else:
                rs485 = fresh_state(self._hass, controls.control, now, TOP_UP_MAX_AGE)
                expected = forcible_charge_power(self._hass, current, charge_w)
                if (
                    controls.power != current.power or unit.mode is not WorkMode.SELF or unit.soc is None
                    or rs485 is None or rs485.state != "on" or not expected
                ):
                    raise HomeAssistantError(invalid_command)
                if set_power:
                    permitted = type(data.get("value")) is int and data == {"value": expected}
                else:
                    state = fresh_state(self._hass, controls.power, now, TOP_UP_MAX_AGE)
                    power = read_number(state, {"W": 1.0}, implicit_unit="W")
                    permitted = power is not None and power.value == expected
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
