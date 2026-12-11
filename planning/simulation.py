"""Run hypothetical battery and appliance decisions without any execution adapter."""

from dataclasses import replace
from datetime import datetime, tzinfo

from ..models.appliances import Appliance, LoadSnapshot, Recovery, ev_state
from ..models.battery import Battery, EvState, FleetSnapshot, Setting
from ..models.readings import MeterSnapshot, Reading
from ..models.state import SimulationResult
from ..settings import BatteryPolicy
from .appliances import CAPACITY_RISK, ApplianceSupervisor
from .battery import ReserveSchedule
from .simulation_battery import SimulationBatteryPlanner
from .capacity import CapacityAssessment, Risk


class SimulationPipeline:
    """Own simulation policy history and simulated appliance pause ownership."""

    def __init__(
        self,
        *,
        local_tz: tzinfo,
        reserve_schedule: ReserveSchedule,
        policy: BatteryPolicy,
        recovery: Recovery,
    ) -> None:
        self._batteries = SimulationBatteryPlanner(
            local_tz=local_tz, reserve_schedule=reserve_schedule, policy=policy
        )
        self._loads = ApplianceSupervisor(recovery)

    def configure(self, policy: BatteryPolicy, recovery: Recovery) -> None:
        self._batteries.configure(policy)
        self._loads.recovery = recovery

    def restore_ownership(self, stored: dict | None) -> None:
        self._loads = ApplianceSupervisor(self._loads.recovery, stored)

    def storage_data(self) -> dict:
        return self._loads.storage_data()

    def observe(
        self,
        *,
        now: datetime,
        meter: MeterSnapshot,
        assessment: CapacityAssessment,
        fleet: tuple[Battery, ...],
        loads: tuple[Appliance, ...],
        pv: Reading[float] | None,
    ) -> SimulationResult:
        simulated_ev = ev_state(loads[0], now, pause_owned=self._loads.ev_pause_owned)
        batteries = self._batteries.observe(
            FleetSnapshot(
                now=now,
                batteries=fleet,
                grid=meter.power,
                solar_w=pv.value if pv else None,
                ev=simulated_ev,
                # This is only a counterfactual plan. The arbiter exposes discharge
                # into an active EV only after the EV step and unavoidable capacity risk.
                ev_intervention_exhausted=simulated_ev is EvState.ACTIVE
                and assessment.risk is Risk.UNAVOIDABLE,
                capacity_risk=assessment.risk,
                reduction_w=assessment.required_reduction_w,
                allowed_import_w=assessment.remaining_allowed_average_w,
                # Meter register and Ohme status do not prove a tariff or a no-start interlock.
            )
        )
        coordination = self._loads.observe(
            LoadSnapshot(
                now=now,
                capacity=assessment,
                grid=meter.power,
                battery_plan=batteries,
                batteries=fleet,
                appliances=loads,
            )
        )
        if coordination.next_step or assessment.risk in CAPACITY_RISK:
            # Do not publish independent battery actions beside the selected intervention.
            proposed = coordination.next_step
            batteries = replace(
                batteries,
                proposals=tuple(
                    item
                    for item in (
                        proposed.native
                        if proposed and coordination.status == "proposal_only"
                        else ()
                    )
                    if item in batteries.proposals
                ),
            )
        elif coordination.grid_inhibited:
            batteries = replace(
                batteries,
                proposals=tuple(
                    item for item in batteries.proposals if item.setting is not Setting.START_GRID
                ),
            )
        return SimulationResult(batteries=batteries, coordination=coordination)
