"""Represent optional appliance power and operating-state measurements.

These records support household monitoring; HEMS does not pause or resume loads.
"""

from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from .readings import Reading

CONTROL_MAX_AGE = timedelta(seconds=75)


class Load(StrEnum):
    """Appliance identities supported by the optional monitoring bindings."""

    WASHER = "washer"
    DISHWASHER = "dishwasher"
    DRYER = "dryer"


class Operation(StrEnum):
    """Common operating states used to normalize appliance-specific status text."""

    ACTIVE = "active"
    PAUSED = "paused"
    WAITING = "waiting"
    IDLE = "idle"
    FINISHED = "finished"


@dataclass(frozen=True, slots=True, kw_only=True)
class Appliance:
    """One appliance's available power and operating-state readings."""

    load: Load
    operation: Reading[Operation] | None = None
    power: Reading[float] | None = None
