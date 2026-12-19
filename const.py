"""Shared configuration keys, defaults, source roles and unit conversions.

Keeps setup forms, settings and telemetry adapters aligned on the same identifiers.
"""

from dataclasses import dataclass
from datetime import timedelta

DOMAIN = "hems"
RECONCILE_INTERVAL = timedelta(seconds=5)
METER_MAX_AGE = timedelta(seconds=20)
BATTERY_MAX_AGE = timedelta(seconds=25)
CAPACITY_TARGET = "capacity_target_w"
DEFAULT_CAPACITY_TARGET_W = 2_500
TOP_UP_POWER = "top_up_charge_power_w"
DEFAULT_TOP_UP_POWER_W = 800
MAX_TOP_UP_POWER_W = 2500
TOP_UP_TARGET = "top_up_target_soc"
DEFAULT_TOP_UP_TARGET_SOC = 40
AUTOMATIC_MANAGEMENT = "automatic_management"
OFF_PEAK_TOP_UP = "off_peak_top_up"
CAPACITY_PROTECTION = "capacity_protection"

POWER_UNITS = {"W": 1.0, "kW": 1_000.0}
ENERGY_UNITS = {"Wh": 1.0, "kWh": 1_000.0}

GRID_POWER = "grid_power"
IMPORT_ENERGY = "import_energy"
NATIVE_DEMAND = "native_demand"
MONTHLY_PEAK = "monthly_peak"
TARIFF_REGISTER = "tariff_register"


@dataclass(frozen=True, slots=True)
class MeterInput:
    """A meter source role, suggested entity ID and required sensor device class."""

    suggested: str
    device_class: str
    units: dict[str, float] | None = None
    required: bool = False


METER_INPUTS = {
    GRID_POWER: MeterInput("sensor.p1_meter_power", "power", POWER_UNITS, required=True),
    IMPORT_ENERGY: MeterInput(
        "sensor.p1_meter_energy_import", "energy", ENERGY_UNITS, required=True
    ),
    NATIVE_DEMAND: MeterInput("sensor.p1_meter_average_demand", "power", POWER_UNITS),
    MONTHLY_PEAK: MeterInput("sensor.p1_meter_peak_demand_current_month", "power", POWER_UNITS),
    TARIFF_REGISTER: MeterInput("sensor.p1_meter_tariff", "enum"),
}
