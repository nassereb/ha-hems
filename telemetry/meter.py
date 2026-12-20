"""Read configured grid meter entities into forecasting inputs.

Converts power to W and import energy to Wh while preserving sign and report
times. Missing, invalid or stale values remain unavailable to the capacity engine.
"""

from collections.abc import Mapping
from datetime import datetime

from homeassistant.core import HomeAssistant, State

from ..const import (
    ENERGY_UNITS, GRID_POWER, IMPORT_ENERGY, METER_MAX_AGE,
    MONTHLY_PEAK, NATIVE_DEMAND, POWER_UNITS, TARIFF_REGISTER,
)
from ..models.readings import MeterSnapshot, Reading
from .entities import fresh_state, read_number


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
            power=self._number(GRID_POWER, POWER_UNITS, now, signed=True),
            imported_energy=self._number(IMPORT_ENERGY, ENERGY_UNITS, now),
            native_demand=self._number(NATIVE_DEMAND, POWER_UNITS, now),
            monthly_peak=self._number(MONTHLY_PEAK, POWER_UNITS, now),
            tariff_register=Reading(tariff.state, tariff.last_reported) if tariff else None,
        )

    def _state(self, role: str, now: datetime) -> State | None:
        return fresh_state(self._hass, self._bindings.get(role), now, METER_MAX_AGE)

    def _number(
        self, role: str, units: dict[str, float], now: datetime, *, signed: bool = False
    ) -> Reading[float] | None:
        return read_number(self._state(role, now), units, signed=signed)
