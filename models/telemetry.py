"""Group the telemetry collected for one coordinator evaluation.

This input snapshot precedes forecasting and planning; HemsState holds the
subsequent evaluated result presented to Home Assistant.
"""

from dataclasses import dataclass
from datetime import datetime

from .appliances import Appliance
from .battery import Battery
from .readings import MeterSnapshot, Reading


@dataclass(frozen=True, slots=True)
class TelemetrySnapshot:
    """Meter, battery, appliance and PV inputs collected in one read pass.

    observed_at marks collection; each reading retains its own source report time.
    """

    observed_at: datetime
    meter: MeterSnapshot
    fleet: tuple[Battery, ...]
    appliances: tuple[Appliance, ...]
    measured_pv: Reading[float] | None
