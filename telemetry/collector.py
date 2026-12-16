"""Collect meter, battery, appliance and PV inputs in one read pass.

Combines source adapters into a TelemetrySnapshot for the coordinator and fresh
executor prechecks, preserving each source's timestamps and freshness limits.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant

from ..models.telemetry import TelemetrySnapshot
from .loads import ApplianceTelemetry
from .marstek import MarstekTelemetry
from .meter import MeterTelemetry


class HemsTelemetry:
    """Own source adapters and the union of entity IDs HEMS should listen to.

    Each read() collects current HA states rather than returning a cached snapshot.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        bindings: Mapping[str, str],
        options: Mapping[str, Any],
    ) -> None:
        self.meter = MeterTelemetry(hass, bindings)
        self.marstek = MarstekTelemetry(hass, options)
        self.loads = ApplianceTelemetry(hass, options)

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
