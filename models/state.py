"""Immutable results for simulation, live control, and the published HEMS view."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .appliances import Appliance, Coordination
from .battery import Battery, BatteryPlan, FleetSnapshot, underlying_net_demand
from .readings import MeterSnapshot, Reading
from ..planning.capacity import CapacityAssessment

if TYPE_CHECKING:
    from ..telemetry.marstek import NativeSettingChange


@dataclass(frozen=True, slots=True)
class SimulationResult:
    """Hypothetical decisions; never evidence that a command was executed."""

    batteries: BatteryPlan
    coordination: Coordination


@dataclass(frozen=True, slots=True)
class LiveControlResult:
    """Live planner result and current authority; delivered power is measured separately."""

    armed: bool = False
    plan: BatteryPlan | None = None
    authorized_discharge_w: int = 0


@dataclass(frozen=True, slots=True)
class HemsState:
    """Published observations with distinct hypothetical and live results."""

    meter: MeterSnapshot
    capacity: CapacityAssessment
    simulation: SimulationResult
    live: LiveControlResult
    appliances: tuple[Appliance, ...]
    fleet: tuple[Battery, ...]
    measured_pv: Reading[float] | None
    evaluated_at: datetime
    last_success: datetime | None
    notices_visible: bool
    native_setting_changes: tuple[NativeSettingChange, ...] = ()

    @property
    def meter_ready(self) -> bool:
        return self.meter.power is not None and self.meter.imported_energy is not None

    @property
    def net_demand_w(self) -> float | None:
        return underlying_net_demand(
            FleetSnapshot(now=self.evaluated_at, batteries=self.fleet, grid=self.meter.power)
        )
