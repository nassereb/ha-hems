"""Define and validate household policy settings and their defaults.

Used by configuration forms, number entities and discharge planning.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo
from math import isfinite
from typing import Any

from .models.battery import EMERGENCY_SOC, FLEET_LIMIT_W, UNIT_LIMIT_W
from .const import (
    CAPACITY_TARGET, DEFAULT_CAPACITY_TARGET_W, DEFAULT_TOP_UP_POWER_W,
    MAX_TOP_UP_POWER_W, TOP_UP_POWER, DEFAULT_TOP_UP_TARGET_SOC, TOP_UP_TARGET,
)


@dataclass(frozen=True, slots=True)
class NumberSetting:
    """Default, bounds and unit for one whole-number household setting."""

    default: int
    low: int
    high: int
    unit: str

    def validate(self, value: float) -> int:
        if (
            isinstance(value, bool)
            or not isfinite(value)
            or not self.low <= value <= self.high
            or value != int(value)
        ):
            raise ValueError(
                f"Enter a whole number between {self.low} and {self.high} {self.unit}."
            )
        return int(value)


POLICY_NUMBERS = {
    "peak_soc_reserve": NumberSetting(20, EMERGENCY_SOC, 100, "%"),
    "emergency_soc_reserve": NumberSetting(EMERGENCY_SOC, EMERGENCY_SOC, 100, "%"),
}
NUMBERS = {
    CAPACITY_TARGET: NumberSetting(DEFAULT_CAPACITY_TARGET_W, 100, 50_000, "W"),
    TOP_UP_POWER: NumberSetting(DEFAULT_TOP_UP_POWER_W, 100, MAX_TOP_UP_POWER_W, "W"),
    TOP_UP_TARGET: NumberSetting(DEFAULT_TOP_UP_TARGET_SOC, 10, 100, "%"),
    **POLICY_NUMBERS,
}


def off_peak(now: datetime, local_tz: tzinfo) -> bool:
    """Weekends and weekday nights in the installation's local time."""
    local = now.astimezone(local_tz)
    return local.weekday() >= 5 or local.hour < 7 or local.hour >= 22


DISCHARGE_LIMITS = "discharge_limits"
FLEET_MAX_DISCHARGE = "fleet_max_discharge_w"
FLEET_MAX_DISCHARGE_SETTING = NumberSetting(FLEET_LIMIT_W, 0, FLEET_LIMIT_W, "W")


@dataclass(frozen=True, slots=True)
class DischargeLimits:
    """Default limits with any stricter installation settings retained on upgrade."""

    site_w: int = FLEET_LIMIT_W
    unit_w: Mapping[str, int] = field(default_factory=dict)
    minimum_soc: Mapping[str, int] = field(default_factory=dict)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> DischargeLimits:
        limits = cls(**options.get(DISCHARGE_LIMITS, {}))
        requested = FLEET_MAX_DISCHARGE_SETTING.validate(
            options.get(FLEET_MAX_DISCHARGE, FLEET_LIMIT_W)
        )
        return replace(limits, site_w=requested) if requested < limits.site_w else limits

    def unit_limit(self, key: str) -> int:
        return min(UNIT_LIMIT_W, self.site_w, self.unit_w.get(key, UNIT_LIMIT_W))


@dataclass(frozen=True, slots=True)
class BatteryPolicy:
    """Household reserves for ordinary discharge and peak support.

    Validates option combinations, including the minimum charge retained for
    peak support relative to the ordinary household reserve.
    """

    peak_soc_reserve: int = 20
    emergency_soc_reserve: int = EMERGENCY_SOC

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> BatteryPolicy:
        values = {
            key: spec.validate(options.get(key, spec.default))
            for key, spec in POLICY_NUMBERS.items()
        }
        if "peak_soc_reserve" not in options:
            values["peak_soc_reserve"] = max(20, values["emergency_soc_reserve"])
        if values["emergency_soc_reserve"] > values["peak_soc_reserve"]:
            raise ValueError("Capacity protection minimum charge cannot exceed the peak protection reserve.")
        return cls(**values)


def number_value(options: Mapping[str, Any], key: str) -> int:
    if key == "peak_soc_reserve":
        return BatteryPolicy.from_options(options).peak_soc_reserve
    return options.get(key, NUMBERS[key].default)


def update_number(
    options: Mapping[str, Any], key: str, value: float
) -> dict[str, Any]:
    """Return one validated options change without mutating the existing config entry."""
    updated = dict(options)
    updated.setdefault("peak_soc_reserve", number_value(options, "peak_soc_reserve"))
    updated[key] = NUMBERS[key].validate(value)
    BatteryPolicy.from_options(updated)
    return updated
