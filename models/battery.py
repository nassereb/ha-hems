"""Shared battery readings, capabilities and planning results.

Separates observed state from desired targets and proposed setting changes.
Telemetry, planning and control use these records without HA service payloads.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from math import isfinite

from ..planning.capacity import Risk
from ..const import METER_MAX_AGE
from .readings import Reading

UNIT_LIMIT_W = 800
FLEET_LIMIT_W = 2400
GRID_SOC = 80
SOLAR_SOC = 100
EMERGENCY_SOC = 10
IDLE_W = 30
DISCHARGE_STOP_TOLERANCE_W = 5
SELF_CONSUMPTION_HEADROOM_W = 200


class WorkMode(StrEnum):
    """Native Marstek operating modes, using the integration's option values."""

    SELF = "anti_feed"
    MANUAL = "manual"
    TRADE = "trade_mode"


class GridMethod(StrEnum):
    """Native mechanisms that can represent a bounded grid-charging lease."""

    SCHEDULE = "bounded_schedule"
    MANUAL = "expiring_manual"


class Strategy(StrEnum):
    """The planner's household operating decision, also exposed in HA status."""

    NOT_CONFIGURED = "not_configured"
    DEGRADED = "degraded"
    PRESERVE = "preserve"
    SELF_CONSUMPTION = "self_consumption"
    SOLAR = "solar"
    GRID_CHARGE = "grid_charge"
    GRID_BLOCKED = "grid_blocked"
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
    """Available settings and the battery behaviors approved for control.

    Telemetry supplies native ranges; the live pipeline adds behavior flags from
    configured permissions. An exposed entity alone does not prove its behavior.
    """

    self_mode: bool = False
    charge_w: NativeRange | None = None
    discharge_w: NativeRange | None = None
    charge_soc: NativeRange | None = None
    discharge_soc: NativeRange | None = None
    self_limits: bool = False
    limits_across_modes: bool = False
    zero_charge: bool = False
    zero_discharge: bool = False
    solar_only: bool = False
    native_soc_limits: bool = False
    manufacturer_floor: int | None = None
    owner_capacity_floor: int | None = None  # HEMS policy only; never a hardware cutoff.
    safe_self_transition: bool = False
    # Non-None only with verified one-shot expiry, SOC stop, cancellation/readback and safe return.
    bounded_grid: GridMethod | None = None

    @property
    def effective_floor(self) -> int | None:
        if self.manufacturer_floor is None:
            return None
        native_min = (
            self.discharge_soc.minimum if self.native_soc_limits and self.discharge_soc else 0
        )
        return max(EMERGENCY_SOC, self.manufacturer_floor, native_min)


@dataclass(frozen=True, slots=True)
class GridLease:
    """Power and expiry for an independently verified native grid-charge lease."""

    method: GridMethod
    watts: int
    expires_at: datetime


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
    grid_lease: GridLease | None = None  # Must come from verified native readback, not a proposal.


@dataclass(frozen=True, slots=True)
class SiteLimits:
    """Installation power ceilings and approval for batteries to share P1 control.

    Limits include affected circuits and PV; None means the ceiling is unverified.
    """

    discharge_w: int | None = None
    charge_w: int | None = None
    shared_p1: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class FleetSnapshot:
    """Battery, grid and capacity inputs evaluated together for a live decision."""

    now: datetime
    batteries: tuple[Battery, ...] = ()
    grid: Reading[float] | None = None
    solar_w: float | None = None
    off_peak_until: datetime | None = None  # Only from a confirmed tariff + fresh meter register.
    capacity_risk: Risk = Risk.WAITING
    reduction_w: float | None = None
    allowed_import_w: float | None = None
    peak_correction_w: float | None = None  # Signed adjustment to existing peak support.
    capacity_excluded: frozenset[str] = frozenset()  # E.g. a battery still owned by top-up.


def capacity_fleet(s: FleetSnapshot) -> tuple[FleetSnapshot, float]:
    """Use independently ready batteries and reserve site power for excluded peers.

    The measured grid already includes excluded batteries' actual flows. Adding
    only eligible AC gives a conservative demand estimate without inventing
    missing AC readings. Unknown peer caps reserve the full native unit ceiling.
    """
    eligible = []
    reserved = 0.0

    def reservation(b: Battery) -> float:
        cap = b.max_discharge_w
        ac = b.ac
        return max(
            cap if cap is not None and isfinite(cap) and cap >= 0 else UNIT_LIMIT_W,
            max(0, ac.value) if ac is not None and isfinite(ac.value)
            and ac.is_fresh(s.now, timedelta(seconds=25)) else 0,
        )

    for b in s.batteries:
        aligned = (
            b.ac is not None and isfinite(b.ac.value)
            and b.ac.is_fresh(s.now, timedelta(seconds=25))
            and s.grid is not None
            and s.grid.is_fresh(s.now, METER_MAX_AGE)
            and abs(b.ac.reported_at - s.grid.reported_at) <= timedelta(seconds=15)
        )
        if (
            b.key not in s.capacity_excluded
            and aligned and -IDLE_W <= b.ac.value <= UNIT_LIMIT_W
            and b.mode is WorkMode.SELF and b.grid_lease is None
            and b.soc is not None and 0 <= b.soc <= 100
            and all(value is not None and isfinite(value) and value >= 0
                    for value in (b.max_charge_w, b.max_discharge_w))
        ):
            eligible.append(b)
        else:
            reserved += reservation(b)
    # Each reading can align with the grid while spanning too wide a window
    # with another battery. Exclude old outliers instead of vetoing the fleet.
    latest = max((b.ac.reported_at for b in eligible), default=s.now)
    if s.grid is not None:
        latest = max(latest, s.grid.reported_at) if eligible else latest
    aligned_units = []
    for b in eligible:
        if latest - b.ac.reported_at <= timedelta(seconds=15):
            aligned_units.append(b)
        else:
            reserved += reservation(b)
    return replace(s, batteries=tuple(aligned_units)), reserved


def underlying_net_demand(s: FleetSnapshot) -> float | None:
    """Signed grid plus AC battery compensation; keep PV in the net figure."""
    if s.grid is None or not isfinite(s.grid.value) or not s.grid.is_fresh(s.now, METER_MAX_AGE):
        return None
    timestamps = [s.grid.reported_at.astimezone(UTC)]
    total = s.grid.value
    for battery in s.batteries:
        ac = battery.ac
        if ac is None or not isfinite(ac.value) or not ac.is_fresh(s.now, timedelta(seconds=25)):
            return None
        timestamps.append(ac.reported_at.astimezone(UTC))
        total += ac.value
    return total if max(timestamps) - min(timestamps) <= timedelta(seconds=15) else None


@dataclass(frozen=True, slots=True)
class Target:
    """Desired reserve and power allocation for one battery, before command checks."""

    key: str
    reserve: int
    discharge_w: int = 0
    charge_w: int = 0
    solar: bool = False
    charge_cutoff: int | None = None
    discharge_cutoff: int | None = None
    grid: GridLease | None = None


class Setting(StrEnum):
    """Semantic setting names used to bind proposals to native battery controls."""

    CHARGE_W = "max_charge_power"
    DISCHARGE_W = "max_discharge_power"
    CHARGE_SOC = "charging_cutoff_capacity"
    DISCHARGE_SOC = "discharging_cutoff_capacity"
    MODE = "user_work_mode"
    START_GRID = "arm_bounded_grid_charge"
    STOP_GRID = "cancel_bounded_grid_charge"


@dataclass(frozen=True, slots=True)
class Proposal:
    """One requested battery setting change, still subject to executor checks."""

    battery: str
    setting: Setting
    value: int | WorkMode | GridLease | None


@dataclass(frozen=True, slots=True)
class BatteryPlan:
    """A strategy with per-battery targets and reasons that limit execution.

    Targets describe policy intent; they do not prove a command was sent or that
    the battery delivered the requested power.
    """

    strategy: Strategy
    net_demand_w: float | None = None
    reserve: int | None = None
    targets: tuple[Target, ...] = ()  # What policy models; never an executable command.
    proposals: tuple[Proposal, ...] = ()  # Next steps only, after the capability/safety gate.
    blocked: tuple[str, ...] = ()
