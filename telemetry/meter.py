"""Read configured grid meter entities into forecasting inputs.

Converts power to W and import energy to Wh while preserving sign and report
times. Missing, invalid or stale values remain unavailable to the capacity engine.
"""

from collections.abc import Mapping
from datetime import datetime

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, State

from ..const import (
    ENERGY_UNITS, GRID_POWER, IMPORT_ENERGY, METER_MAX_AGE,
    MONTHLY_PEAK, NATIVE_DEMAND, POWER_UNITS, TARIFF_REGISTER,
)
from ..models.readings import MeterSnapshot, Reading, scaled_number
from .marstek import fresh_state


class MeterTelemetry:
    """Apply meter bindings, unit conversion and freshness checks in one place.

    read() returns the grid/import inputs and available demand, peak and tariff data.
    """

    def __init__(self, hass: HomeAssistant, bindings: Mapping[str, str]) -> None:
        self._hass = hass
        self._bindings = bindings

    @property
    def entity_ids(self) -> set[str]:
        return set(self._bindings.values())

    def read(self, now: datetime) -> MeterSnapshot:
        tariff = self._state(TARIFF_REGISTER, now)
        return MeterSnapshot(
            power=self._number(GRID_POWER, POWER_UNITS, now, allow_negative=True),
            imported_energy=self._number(IMPORT_ENERGY, ENERGY_UNITS, now),
            native_demand=self._number(NATIVE_DEMAND, POWER_UNITS, now),
            monthly_peak=self._number(MONTHLY_PEAK, POWER_UNITS, now),
            tariff_register=Reading(tariff.state, tariff.last_reported) if tariff else None,
        )

    def _state(self, role: str, now: datetime) -> State | None:
        return fresh_state(self._hass, self._bindings.get(role), now, METER_MAX_AGE)

    def _number(
        self, role: str, units: dict[str, float], now: datetime, *, allow_negative: bool = False
    ) -> Reading[float] | None:
        if (state := self._state(role, now)) is None:
            return None
        value = scaled_number(
            state.state,
            state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            units,
            allow_negative=allow_negative,
        )
        return Reading(value, state.last_reported) if value is not None else None
