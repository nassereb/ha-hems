"""Read optional household appliance and solar sensors for monitoring.

Maps washer operation states and appliance power readings into shared records.
These observations do not grant appliance-control authority or drive battery plans.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from ..models.appliances import CONTROL_MAX_AGE, Appliance, Load, Operation
from ..const import POWER_UNITS
from .entities import fresh_state, read_number
from ..models.readings import Reading

LOAD_SOURCES = "load_sources"
MEASURED_PV = "measured_pv"
LOAD_SUGGESTIONS = {
    "washer_status": "sensor.wasmachine_operation_state",
    "washer_power": "sensor.plug_08_power",
    "dishwasher_power": "sensor.plug_06_power",
    "dryer_power": "sensor.plug_07_power",
}

_WASHER = {
    "run": Operation.ACTIVE,
    "pause": Operation.PAUSED,
    "delayedstart": Operation.WAITING,
    "inactive": Operation.IDLE,
    "ready": Operation.IDLE,
    "finished": Operation.FINISHED,
}


class HouseholdTelemetry:
    """Collect configured solar, washer, dishwasher and dryer observations.

    Normalizes supported status text and power units while retaining missing data.
    """

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        self._hass = hass
        self._pv = options.get(MEASURED_PV)
        self._sources = {
            key: entity for key, entity in options.get(LOAD_SOURCES, {}).items()
            if key in LOAD_SUGGESTIONS
        }

    @property
    def entity_ids(self) -> set[str]:
        entities = set(self._sources.values())
        if self._pv is not None:
            entities.add(self._pv)
        return entities

    def solar(self, now: datetime) -> Reading[float] | None:
        return read_number(fresh_state(self._hass, self._pv, now, CONTROL_MAX_AGE), POWER_UNITS)

    def read(self, now: datetime) -> tuple[Appliance, ...]:
        def state(key: str, age: timedelta = CONTROL_MAX_AGE):
            return fresh_state(self._hass, self._sources.get(key), now, age)

        def operation(key: str, mapping: dict[str, Operation]) -> Reading[Operation] | None:
            raw = state(key)
            if raw is not None and raw.state in mapping:
                return Reading(mapping[raw.state], raw.last_reported)
            return None

        return (
            Appliance(
                load=Load.WASHER,
                operation=operation("washer_status", _WASHER),
                power=read_number(state("washer_power"), POWER_UNITS),
            ),
            Appliance(
                load=Load.DISHWASHER, power=read_number(state("dishwasher_power"), POWER_UNITS)
            ),
            Appliance(load=Load.DRYER, power=read_number(state("dryer_power"), POWER_UNITS)),
        )
