"""Validated HEMS settings. None can grant electrical or firmware permission."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

from .models.appliances import RECOVERY_BOUNDS, RECOVERY_DEFAULTS, RECOVERY_OPTIONS, Recovery
from .models.battery import EMERGENCY_SOC, GRID_SOC, SOLAR_SOC, UNIT_LIMIT_W
from .const import (
    CAPACITY_TARGET, DEFAULT_CAPACITY_TARGET_W, DEFAULT_TOP_UP_POWER_W,
    MAX_TOP_UP_POWER_W, TOP_UP_POWER, DEFAULT_TOP_UP_TARGET_SOC, TOP_UP_TARGET,
)

BATTERY_LIMITS = "simulation_battery_limits"
SHOW_NOTICES = "show_simulation_notices"


@dataclass(frozen=True, slots=True)
class NumberSetting:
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
    "operational_import_w": NumberSetting(2200, 100, 50_000, "W"),
    "discharge_threshold_w": NumberSetting(500, 100, 3000, "W"),
    "discharge_hysteresis_w": NumberSetting(50, 1, 1000, "W"),
    "grid_soc_target": NumberSetting(GRID_SOC, 10, GRID_SOC, "%"),
    "solar_soc_target": NumberSetting(SOLAR_SOC, 10, SOLAR_SOC, "%"),
    "emergency_soc_reserve": NumberSetting(EMERGENCY_SOC, EMERGENCY_SOC, 100, "%"),
}
NUMBERS = {
    CAPACITY_TARGET: NumberSetting(DEFAULT_CAPACITY_TARGET_W, 100, 50_000, "W"),
    TOP_UP_POWER: NumberSetting(DEFAULT_TOP_UP_POWER_W, 100, MAX_TOP_UP_POWER_W, "W"),
    TOP_UP_TARGET: NumberSetting(DEFAULT_TOP_UP_TARGET_SOC, 10, 100, "%"),
    **POLICY_NUMBERS,
    **{
        key: NumberSetting(RECOVERY_DEFAULTS[key], *bounds, "W" if key == "margin_w" else "s")
        for key, bounds in RECOVERY_BOUNDS.items()
    },
}
UNIT_CAP = NumberSetting(UNIT_LIMIT_W, 0, UNIT_LIMIT_W, "W")


@dataclass(frozen=True, slots=True)
class UnitCaps:
    charge_w: int = UNIT_LIMIT_W
    discharge_w: int = UNIT_LIMIT_W


@dataclass(frozen=True, slots=True)
class BatteryPolicy:
    operational_import_w: int = 2200
    discharge_threshold_w: int = 500
    discharge_hysteresis_w: int = 50
    grid_soc_target: int = GRID_SOC
    solar_soc_target: int = SOLAR_SOC
    emergency_soc_reserve: int = EMERGENCY_SOC
    unit_caps: Mapping[str, UnitCaps] = field(default_factory=dict)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> BatteryPolicy:
        values = {
            key: spec.validate(options.get(key, spec.default))
            for key, spec in POLICY_NUMBERS.items()
        }
        if values["discharge_hysteresis_w"] >= values["discharge_threshold_w"]:
            raise ValueError("Discharge hysteresis must be smaller than the activation threshold.")
        return cls(
            **values,
            unit_caps={
                key: UnitCaps(
                    UNIT_CAP.validate(value.get("charge_w", UNIT_LIMIT_W)),
                    UNIT_CAP.validate(value.get("discharge_w", UNIT_LIMIT_W)),
                )
                for key, value in options.get(BATTERY_LIMITS, {}).items()
            },
        )


def number_value(options: Mapping[str, Any], key: str, device: str | None = None) -> int:
    if device is not None:
        return options.get(BATTERY_LIMITS, {}).get(device, {}).get(key, UNIT_LIMIT_W)
    source = options.get(RECOVERY_OPTIONS, {}) if key in RECOVERY_BOUNDS else options
    return source.get(key, NUMBERS[key].default)


def update_number(
    options: Mapping[str, Any], key: str, value: float, device: str | None = None
) -> dict[str, Any]:
    """Return one validated options change without mutating the existing config entry."""
    updated = dict(options)
    if device is not None:
        limits = dict(options.get(BATTERY_LIMITS, {}))
        limits[device] = {**limits.get(device, {}), key: UNIT_CAP.validate(value)}
        updated[BATTERY_LIMITS] = limits
    elif key in RECOVERY_BOUNDS:
        updated[RECOVERY_OPTIONS] = {
            **options.get(RECOVERY_OPTIONS, {}),
            key: NUMBERS[key].validate(value),
        }
    else:
        updated[key] = NUMBERS[key].validate(value)
    BatteryPolicy.from_options(updated)
    Recovery.from_options(updated.get(RECOVERY_OPTIONS))
    return updated
