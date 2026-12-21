"""Shared battery readings, capabilities and planning results.

Separates observed state from desired targets and proposed setting changes.
Telemetry, planning and control use these records without HA service payloads.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from math import isfinite

from ..const import BATTERY_MAX_AGE
from .readings import Reading

UNIT_LIMIT_W = 800
FLEET_LIMIT_W = 2400
EMERGENCY_SOC = 10
IDLE_W = 30
DISCHARGE_STOP_TOLERANCE_W = 5
TOP_UP_PENDING = "off_peak_top_up_pending"


@dataclass(frozen=True, slots=True)
class DischargeLimits:
    """Fleet and per-battery constraints for discharge allocation."""

    site_w: int = FLEET_LIMIT_W
    unit_w: Mapping[str, int] = field(default_factory=dict)
    minimum_soc: Mapping[str, int] = field(default_factory=dict)

    def unit_limit(self, key: str) -> int:
        return min(UNIT_LIMIT_W, self.site_w, self.unit_w.get(key, UNIT_LIMIT_W))


class WorkMode(StrEnum):
    """Native Marstek operating modes, using the integration's option values."""

    SELF = "anti_feed"
    MANUAL = "manual"
    TRADE = "trade_mode"


class Strategy(StrEnum):
    """The planner's household operating decision, also exposed in HA status."""

    NOT_CONFIGURED = "not_configured"
    DEGRADED = "degraded"
    PRESERVE = "preserve"
    SELF_CONSUMPTION = "self_consumption"
    SOLAR = "solar"
    CAPACITY = "capacity"


@dataclass(frozen=True, slots=True)
class NativeRange:
    """A setting's supported minimum, maximum and increment for safe rounding."""

    minimum: int
    maximum: int
    step: int

    def below(self, value: float) -> int | None:
        """Round down on the native grid; never round up an allocation."""
        if self.step <= 0 or self.minimum < 0 or min(value, self.maximum) < self.minimum:
            return None
        return (
            self.minimum + int((min(value, self.maximum) - self.minimum) // self.step) * self.step
        )

    def accepts(self, value: int) -> bool:
        return self.below(value) == value


@dataclass(frozen=True, slots=True, kw_only=True)
class Capabilities:
    """Native modes and number ranges supplied by Marstek telemetry."""

    self_mode: bool = False
    charge_w: NativeRange | None = None
    discharge_w: NativeRange | None = None
    discharge_soc: NativeRange | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Battery:
    """One battery's usable readings and capabilities at an evaluation.

    AC power is positive for discharge and negative for charging. Missing values
    stay None so planning and control can distinguish them from real zeroes.
    """

    key: str
    capabilities: Capabilities
    soc: float | None = None
    ac: Reading[float] | None = None
    mode: WorkMode | None = None
    max_charge_w: float | None = None
    max_discharge_w: float | None = None
    charge_cutoff: float | None = None
    discharge_cutoff: float | None = None

    @property
    def discharge_cap_ready(self) -> bool:
        limit = self.capabilities.discharge_w
        return (
            self.mode is WorkMode.SELF
            and self.capabilities.self_mode
            and limit is not None
            and limit.accepts(0)
            and self.max_discharge_w is not None
            and isfinite(self.max_discharge_w)
            and self.max_discharge_w >= 0
        )

    @property
    def discharge_ready(self) -> bool:
        return self.discharge_cap_ready and self.soc is not None and 0 <= self.soc <= 100


@dataclass(frozen=True, slots=True, kw_only=True)
class FleetSnapshot:
    """Battery readbacks for one fleet evaluation."""

    now: datetime
    batteries: tuple[Battery, ...] = ()


@dataclass(frozen=True, slots=True)
class FleetPower:
    """AC power reports available for household demand estimation."""

    all: tuple[Reading[float] | None, ...]
    available: tuple[Reading[float], ...]
    has_owned_support: bool


@dataclass(frozen=True, slots=True)
class PowerWindow:
    """Report times usable for a particular power request."""

    start: datetime
    end: datetime

    def includes(self, reading: Reading[float]) -> bool:
        return self.start <= reading.reported_at <= self.end


@dataclass(frozen=True, slots=True, kw_only=True)
class DischargeGoal:
    """Aggregate power request and allocation constraints supplied by policy."""

    watts: float
    increase_budget_w: float
    reserve: int
    ordinary_reserve: int
    strategy: Strategy
    allow_partial: bool = False
    reports: PowerWindow | None = None
    reduce_owned_only: bool = False
    hold_until_soc: int | None = None


def available_discharge_power(unit: Battery, now: datetime) -> Reading[float] | None:
    """Power from a battery ready to contribute independently."""
    ac = unit.ac
    if (
        unit.discharge_ready and ac is not None and ac.is_fresh(now, BATTERY_MAX_AGE)
        and -IDLE_W <= ac.value <= UNIT_LIMIT_W
    ):
        return ac
    return None


@dataclass(frozen=True, slots=True)
class Target:
    """Desired reserve and power allocation for one battery, before command checks."""

    key: str
    reserve: int
    discharge_w: int = 0


class Setting(StrEnum):
    """Semantic names for native Marstek settings."""

    CHARGE_W = "max_charge_power"
    DISCHARGE_W = "max_discharge_power"
    CHARGE_SOC = "charging_cutoff_capacity"
    DISCHARGE_SOC = "discharging_cutoff_capacity"
    MODE = "user_work_mode"


@dataclass(frozen=True, slots=True)
class NativeSettingChange:
    """Observed change to a battery setting and its attributed source."""

    battery: str
    setting: str
    previous: str | float
    current: str | float
    observed_at: datetime
    source: str


@dataclass(frozen=True, slots=True)
class DischargeCommand:
    """One requested native discharge cap, subject to executor checks."""

    battery: str
    watts: int
    peak: bool = False


@dataclass(frozen=True, slots=True)
class BatteryPlan:
    """A strategy with per-battery targets and reasons that limit execution.

    Targets describe policy intent; they do not prove a command was sent or that
    the battery delivered the requested power.
    """

    strategy: Strategy
    reserve: int | None = None
    targets: tuple[Target, ...] = ()  # What policy models; never an executable command.
    blocked: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LiveControlResult:
    """Fleet discharge plan and current authority to apply it."""

    armed: bool = False
    plan: BatteryPlan | None = None
    authorized_discharge_w: int = 0


@dataclass(frozen=True, slots=True, kw_only=True)
class FleetStatus:
    """Fleet facts needed to explain battery control in Home Assistant."""

    configured: bool
    waiting_for_readbacks: bool
    write_pending: bool
    armed: frozenset[str]
    owned_support: frozenset[str]
    top_up_enabled: bool
    top_up_engaged: bool
    top_up_status: str
    plan: BatteryPlan | None
    batteries: tuple[Battery, ...]
