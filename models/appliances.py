"""Optional appliance measurements."""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from .readings import Reading

CONTROL_MAX_AGE = timedelta(seconds=75)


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


@dataclass(frozen=True, slots=True, kw_only=True)
class Appliance:
    load: Load
    operation: Reading[Operation] | None = None
    power: Reading[float] | None = None
