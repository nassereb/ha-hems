"""The evaluated HEMS state published by the coordinator.

Keeps meter/capacity observations alongside live control results so HA entities
can explain planned actions separately from measured battery output.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .appliances import Appliance
from .battery import Battery, BatteryPlan, FleetSnapshot, underlying_net_demand
from .readings import MeterSnapshot, Reading
from ..planning.capacity import CapacityAssessment

if TYPE_CHECKING:
    from ..telemetry.marstek import NativeSettingChange


@dataclass(frozen=True, slots=True)
class LiveControlResult:
    """The current live plan and approved discharge envelope after evaluation.

    Authority describes what control may request; actual power comes from readings.
    """

    armed: bool = False
    plan: BatteryPlan | None = None
    authorized_discharge_w: int = 0


@dataclass(frozen=True, slots=True)
class HemsState:
    """One published evaluation shared by sensors and diagnostics.

    Includes source readings, the quarter forecast, control results and recent
    setting changes, with timestamps for the evaluation and last usable meter data.
    """

    meter: MeterSnapshot
    capacity: CapacityAssessment
    live: LiveControlResult
    appliances: tuple[Appliance, ...]
    fleet: tuple[Battery, ...]
    measured_pv: Reading[float] | None
    evaluated_at: datetime
    last_success: datetime | None
    native_setting_changes: tuple[NativeSettingChange, ...] = ()

    @property
    def meter_ready(self) -> bool:
        return self.meter.power is not None and self.meter.imported_energy is not None

    @property
    def net_demand_w(self) -> float | None:
        return underlying_net_demand(
            FleetSnapshot(now=self.evaluated_at, batteries=self.fleet, grid=self.meter.power)
        )
