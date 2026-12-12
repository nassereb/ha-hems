"""Inputs and records for simulation-only load coordination."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import IntEnum, StrEnum
from math import isfinite

from .battery import Battery, BatteryPlan, Proposal
from ..planning.capacity import CapacityAssessment
from .readings import Reading

CONTROL_MAX_AGE = timedelta(seconds=75)
ACTIVE_W = 100
IDLE_W = 50
RECOVERY_OPTIONS = "load_recovery"
RECOVERY_DEFAULTS = {
    "margin_w": 300,
    "hold_seconds": 60,
    "minimum_pause_seconds": 120,
    "warn_after_seconds": 1800,
}
RECOVERY_BOUNDS = {
    "margin_w": (50, 1500),
    "hold_seconds": (15, 600),
    "minimum_pause_seconds": (30, 1800),
    "warn_after_seconds": (60, 7200),
}


class Load(StrEnum):
    WASHER = "washer"
    DISHWASHER = "dishwasher"
    DRYER = "dryer"


class Operation(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    WAITING = "waiting"
    IDLE = "idle"
    FINISHED = "finished"


class Step(IntEnum):
    STOP_GRID = 1
    DISCHARGE = 2
    PAUSE_WASHER = 3
    DISHWASHER_NOTICE = 4
    DRYER_NOTICE = 5
    RESUME = 6


@dataclass(frozen=True, slots=True, kw_only=True)
class Appliance:
    load: Load
    operation: Reading[Operation] | None = None
    power: Reading[float] | None = None
    can_pause: bool = False
    can_resume: bool = False
    session: str | None = None
    pause_marker: str | None = None
    restart_w: float | None = None

    def watts(self, now: datetime) -> float | None:
        if (
            self.power is not None
            and self.power.is_fresh(now, CONTROL_MAX_AGE)
            and isfinite(self.power.value)
            and self.power.value >= 0
        ):
            return self.power.value
        return None

    def state(self, now: datetime) -> Operation | None:
        if self.operation is not None and self.operation.is_fresh(now, CONTROL_MAX_AGE):
            return self.operation.value
        return None

    def active(self, now: datetime) -> bool:
        watts = self.watts(now)
        return watts is not None and watts >= ACTIVE_W


@dataclass(frozen=True, slots=True)
class Recovery:
    margin_w: int = 300
    hold_seconds: int = 60
    minimum_pause_seconds: int = 120
    warn_after_seconds: int = 1800

    @classmethod
    def from_options(cls, raw: dict | None) -> Recovery:
        data = RECOVERY_DEFAULTS | (raw or {})
        values = []
        for field, (low, high) in RECOVERY_BOUNDS.items():
            value = float(data[field])
            if not low <= value <= high or not value.is_integer():
                raise ValueError(f"Invalid recovery setting: {field}")
            values.append(int(value))
        if values[3] < values[2]:
            raise ValueError("Warning time is shorter than the minimum pause")
        return cls(*values)


@dataclass(frozen=True, slots=True)
class PauseOwner:
    load: Load
    session: str
    marker: str
    since: datetime
    restart_w: float

    @classmethod
    def from_json(cls, load: Load, data: dict) -> PauseOwner:
        since = datetime.fromisoformat(data["since"])
        restart = float(data["restart_w"])
        if (
            load is not Load.WASHER
            or since.utcoffset() is None
            or not isfinite(restart)
            or restart <= 0
            or not all(
                isinstance(data[key], str) and 0 < len(data[key]) <= 200
                for key in ("session", "marker")
            )
        ):
            raise ValueError("Invalid pause ownership")
        return cls(load, data["session"], data["marker"], since, restart)


@dataclass(frozen=True, slots=True)
class CommandReceipt:
    """Trusted dispatch evidence for tests/future adapters, not a success or a HA service API."""

    ticket: str
    submitted_at: datetime
    accepted: bool
    pause_marker: str | None = None


@dataclass(frozen=True, slots=True)
class Intervention:
    ticket: str
    step: Step
    proposed_at: datetime
    expires_at: datetime
    load: Load | None = None
    native: tuple[Proposal, ...] = ()
    session: str | None = None
    restart_w: float | None = None
    discharge_before: tuple[tuple[str, float], ...] = ()
    notice: str | None = None

    @property
    def public_code(self) -> str:
        """A notice may occupy a pause rank without proposing a pause."""
        return self.notice or self.step.name.lower()


@dataclass(frozen=True, slots=True)
class Coordination:
    status: str
    next_step: Intervention | None = None
    notices: tuple[str, ...] = ()
    paused: tuple[Load, ...] = ()
    grid_inhibited: bool = False
    previous_outcome: str | None = None
    last_notice: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LoadSnapshot:
    now: datetime
    capacity: CapacityAssessment
    grid: Reading[float] | None
    battery_plan: BatteryPlan
    batteries: tuple[Battery, ...] = ()
    appliances: tuple[Appliance, ...] = ()

    def load(self, load: Load) -> Appliance:
        return next(
            (device for device in self.appliances if device.load is load), Appliance(load=load)
        )
