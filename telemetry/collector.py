"""Collect HEMS input measurements through a single read-only boundary."""

from collections.abc import Mapping
from datetime import datetime, tzinfo
from typing import Any

from homeassistant.core import HomeAssistant

from ..models.telemetry import TelemetrySnapshot
from .loads import ApplianceTelemetry
from .marstek import MarstekTelemetry
from .meter import MeterTelemetry


class HemsTelemetry:
    """Own the source adapters; read() always collects current entity states."""

    def __init__(
        self,
        hass: HomeAssistant,
        bindings: Mapping[str, str],
        options: Mapping[str, Any],
        local_tz: tzinfo,
    ) -> None:
        self.meter = MeterTelemetry(hass, bindings)
        self.marstek = MarstekTelemetry(hass, options)
        self.loads = ApplianceTelemetry(hass, options, local_tz)

    @property
    def entity_ids(self) -> set[str]:
        return self.meter.entity_ids | self.marstek.entity_ids | self.loads.entity_ids

    def read(self, now: datetime) -> TelemetrySnapshot:
        """No caching or polling: source timestamps and adapter age limits are preserved."""
        meter = self.meter.read(now)
        appliances = self.loads.read(now)
        fleet = self.marstek.batteries(now)
        pv = self.marstek.solar(now)
        return TelemetrySnapshot(
            observed_at=now, meter=meter, fleet=fleet,
            appliances=appliances, measured_pv=pv,
        )
