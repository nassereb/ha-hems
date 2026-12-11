"""One immutable collection of normalized source readings."""

from dataclasses import dataclass
from datetime import datetime

from .appliances import Appliance
from .battery import Battery
from .readings import MeterSnapshot, Reading


@dataclass(frozen=True, slots=True)
class TelemetrySnapshot:
    """Read at one evaluation time; each reading retains its actual report time."""

    observed_at: datetime
    meter: MeterSnapshot
    fleet: tuple[Battery, ...]
    appliances: tuple[Appliance, ...]
    measured_pv: Reading[float] | None
