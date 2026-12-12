"""Behavioral regression tests for simulation and live battery planning."""

import support  # noqa: F401
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import unittest

from hems.models.battery import (
    Battery, Capabilities, FleetSnapshot, NativeRange,
    SiteLimits, Strategy, Target, WorkMode,
)
from hems.models.readings import Reading
from hems.planning.simulation_battery import SimulationBatteryPlanner
from hems.planning.live_battery import LiveBatteryPlanner
from hems.planning.capacity import Risk
from hems.control.permissions import Control, Permission
from hems.control.safety import live_stage
from hems.control.live import LiveControlPipeline
from hems.planning.simulation import SimulationPipeline
from hems.planning.battery import DEFAULT_WINTER
from hems.models.appliances import Appliance, Coordination, Load, Operation, Recovery, Step
from hems.models.battery import BatteryPlan, Proposal, Setting
from hems.models.readings import MeterSnapshot
from hems.models.state import HemsState, LiveControlResult, SimulationResult
from hems.planning.capacity import CapacityAssessment, EnergyEvidence, EnergySource, quarter_at
from hems.settings import BatteryPolicy
from hems.monitoring import SimulationMonitor

NOW = datetime(2026, 12, 11, 12, 5, tzinfo=UTC)
PROOF = Permission(
    owner_ordinary_cap=True, owner_capacity=True, single_writer=True,
    decoded_readback=True, unit_discharge_w=800, site_discharge_w=800,
)
UNIT = Battery(
    key="battery", soc=90, ac=Reading(0.0, NOW), mode=WorkMode.SELF,
    max_charge_w=0, max_discharge_w=0,
    capabilities=Capabilities(
        self_mode=True, discharge_w=NativeRange(0, 800, 1),
        charge_w=NativeRange(0, 800, 1), owner_capacity_floor=10,
    ),
)
FRAME = FleetSnapshot(
    now=NOW, batteries=(UNIT,), grid=Reading(3000.0, NOW),
    capacity_risk=Risk.AT_RISK, reduction_w=500,
)
ARMED = {"battery": frozenset({Control.DISCHARGE, Control.CAPACITY})}


class ExistingPolicyTests(unittest.TestCase):
    def test_simulation_and_live_both_support_peak(self):
        simulation = SimulationBatteryPlanner(local_tz=UTC)
        live = LiveBatteryPlanner(local_tz=UTC, site=SiteLimits(800, 800))
        simulated = simulation.observe(FRAME)
        self.assertEqual(simulated.strategy, Strategy.CAPACITY)
        self.assertEqual(simulated.targets[0].discharge_w, 500)
        plan = live.observe(FRAME)
        self.assertEqual(plan.strategy, Strategy.CAPACITY)
        self.assertEqual(plan.targets[0].discharge_w, 500)

    def test_peak_support_cannot_increase_once_forecast_is_within_target(self):
        unit = replace(UNIT, max_discharge_w=300)
        frame = replace(FRAME, batteries=(unit,), capacity_risk=Risk.WITHIN_TARGET,
                        peak_correction_w=-100)
        candidate = live_stage(frame, (Target("battery", 10, discharge_w=500),),
                               {"battery": PROOF}, ARMED, {}, {"battery"},
                               ordinary_reserve=70)
        self.assertIsNone(candidate)

    def test_low_soc_blocks_peak_support(self):
        frame = replace(FRAME, batteries=(replace(UNIT, soc=10),))
        candidate = live_stage(frame, (Target("battery", 10, discharge_w=500),),
                               {"battery": PROOF}, ARMED, {}, set(), ordinary_reserve=70)
        self.assertIsNone(candidate)


def assessment(risk=Risk.AT_RISK, predicted=2800):
    return CapacityAssessment(
        quarter=quarter_at(NOW), target_w=2500, elapsed_s=300, remaining_s=600,
        budget_wh=625, monthly_peak_w=None, risk=risk,
        evidence=EnergyEvidence(200, 202, NOW, EnergySource.COUNTER),
        predicted_final_w=predicted, required_reduction_w=500,
        remaining_allowed_average_w=2000,
    )


def appliance(operation=Operation.ACTIVE, watts=3000):
    return Appliance(load=Load.WASHER, operation=Reading(operation, NOW),
                     power=Reading(watts, NOW))


def executor(armed=None):
    obj = SimpleNamespace(armed=dict(ARMED if armed is None else armed),
                          owned_capacity=set(), owned_stops={})
    # Match the real executor's dynamic active property.
    class Executor:
        @property
        def active(self):
            return bool(self.armed)

        def observe(self, frame, **kwargs):
            self.observed.append((frame, kwargs))
            if self.on_observe:
                self.on_observe(frame)

    result = Executor()
    result.__dict__.update(vars(obj), observed=[], on_observe=None)
    return result


TOP_UP = SimpleNamespace(temporary_charge_limit=None, temporary_manual_battery=None)


class LivePipelineTests(unittest.TestCase):
    def setUp(self):
        self.options = {}
        self.pipeline = LiveControlPipeline(
            local_tz=UTC, reserve_schedule=DEFAULT_WINTER,
            options=lambda: self.options, permissions={"battery": PROOF},
        )
        self.executor = executor()

    def frame(self, **overrides):
        values = dict(now=NOW, capacity=assessment(), grid=FRAME.grid,
                      counter=Reading(1000, NOW), fleet=(UNIT,), pv=None,
                      executor=self.executor)
        values.update(overrides)
        return self.pipeline.frame(**values)

    def test_live_peak_plan_is_available_during_executor_callback(self):
        candidates = []
        self.executor.on_observe = lambda frame: candidates.append(
            self.pipeline.candidate(frame, self.executor, top_up_engaged=False)
        )
        frame = self.frame()
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertTrue(result.armed)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(result.plan.proposals, ())
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.assertEqual(candidates[0], (
            Proposal("battery", Setting.DISCHARGE_W, result.plan.targets[0].discharge_w),
            Control.CAPACITY,
        ))

    def test_disabled_management_clears_plan_without_dispatch(self):
        self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.executor.armed.clear()
        self.executor.observed.clear()
        result = self.pipeline.observe(None, self.executor, TOP_UP)
        self.assertEqual(result, LiveControlResult())
        self.assertEqual(self.executor.observed, [])

    def test_top_up_blocks_candidate_and_its_temporary_settings_are_forwarded(self):
        top_up = SimpleNamespace(temporary_charge_limit=("battery", 0, 800),
                                 temporary_manual_battery="battery")
        frame = self.frame()
        self.pipeline.observe(frame, self.executor, top_up)
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=True))
        self.assertEqual(self.executor.observed[0][1], vars(top_up))

    def test_capacity_option_is_read_again_at_final_safety_gate(self):
        frame = self.frame()
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.executor.observed[-1][0].capacity_risk, Risk.WAITING)

    def test_disabling_peak_protection_can_release_existing_peak_support(self):
        unit = replace(UNIT, max_discharge_w=500, ac=Reading(500, NOW))
        self.executor.owned_capacity.add("battery")
        frame = self.frame(fleet=(unit,))
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal("battery", Setting.DISCHARGE_W, 0), Control.DISCHARGE,
        ))

    def test_unreliable_meter_never_authorizes_peak_support(self):
        original = assessment()
        cases = [
            dict(counter=None), dict(grid=None),
            dict(capacity=replace(original, quarter=quarter_at(NOW - timedelta(minutes=15)))),
            dict(capacity=replace(original, evidence=replace(original.evidence,
                                                            as_of=NOW - timedelta(seconds=21)))),
            dict(capacity=replace(original, evidence=replace(original.evidence,
                                                            as_of=NOW + timedelta(seconds=1)))),
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                frame = self.frame(**overrides)
                self.pipeline.observe(frame, self.executor, TOP_UP)
                self.assertIn(frame.capacity_risk, {Risk.STALE, Risk.WAITING})
                self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))

    def test_ordinary_discharge_uses_total_demand_while_forecast_is_within_target(self):
        # All 2,778 W of household demand is eligible, regardless of which appliances use it.
        capacity = assessment(Risk.WITHIN_TARGET, predicted=1165)
        for seconds in (0, 10, 20):
            now = NOW + timedelta(seconds=seconds)
            frame = self.frame(
                now=now, capacity=replace(capacity, evidence=replace(capacity.evidence, as_of=now)),
                grid=Reading(2778, now), counter=Reading(1000, now),
                fleet=(replace(UNIT, ac=Reading(0, now)),),
            )
            result = self.pipeline.observe(frame, self.executor, TOP_UP)
            if seconds < 20:
                self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(result.plan.net_demand_w, 2778)
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal("battery", Setting.DISCHARGE_W, 800), Control.DISCHARGE,
        ))

    def test_capability_proof_does_not_mutate_raw_telemetry(self):
        frame = self.frame()
        self.assertFalse(UNIT.capabilities.self_limits)
        self.assertEqual(frame.batteries[0].capabilities.owner_capacity_floor, 10)
        self.assertIsNone(frame.batteries[0].capabilities.manufacturer_floor)
        self.assertIsNot(frame.batteries[0], UNIT)

    def test_configured_threshold_controls_live_discharge_start_and_stop(self):
        self.options.update(discharge_threshold_w=1000, discharge_hysteresis_w=50)
        capacity = assessment(Risk.WITHIN_TARGET, predicted=1165)
        reports = [(0, 800), (10, 800), (20, 800),
                   (25, 1050), (35, 1050), (45, 1050),
                   (50, 1000), (55, 950), (65, 950), (75, 950)]
        for seconds, demand in reports:
            with self.subTest(seconds=seconds, demand=demand):
                now = NOW + timedelta(seconds=seconds)
                unit = replace(UNIT, ac=Reading(0, now), max_discharge_w=800 if seconds > 45 else 0)
                frame = self.frame(
                    now=now, grid=Reading(demand, now), counter=Reading(1000, now), fleet=(unit,),
                    capacity=replace(capacity, evidence=replace(capacity.evidence, as_of=now)),
                )
                result = self.pipeline.observe(frame, self.executor, TOP_UP)
                expected = Strategy.SELF_CONSUMPTION if 45 <= seconds < 75 else Strategy.PRESERVE
                self.assertEqual(result.plan.strategy, expected)
                candidate = self.pipeline.candidate(frame, self.executor, top_up_engaged=False)
                if seconds == 45:
                    self.assertEqual(candidate, (
                        Proposal("battery", Setting.DISCHARGE_W, 800), Control.DISCHARGE,
                    ))
                elif seconds == 75:
                    self.assertEqual(candidate, (
                        Proposal("battery", Setting.DISCHARGE_W, 0), Control.DISCHARGE,
                    ))

    def test_peak_support_is_retained_within_target_only_when_owned(self):
        within = assessment(Risk.WITHIN_TARGET, predicted=2400)
        self.assertIsNone(self.frame(capacity=within).peak_correction_w)
        self.executor.owned_capacity.add("battery")
        frame = self.frame(capacity=within)
        self.assertLess(frame.peak_correction_w, 0)
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))

    def test_result_uses_authority_after_executor_disarms(self):
        self.executor.on_observe = lambda frame: self.executor.armed.clear()
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertFalse(result.armed)
        self.assertEqual(result.authorized_discharge_w, 0)

    def test_unarmed_battery_still_constrains_site_envelope(self):
        permissions = {"battery": replace(PROOF, self_discharge=True),
                       "other": Permission(site_discharge_w=400)}
        pipeline = LiveControlPipeline(local_tz=UTC, reserve_schedule=DEFAULT_WINTER,
                                       options=lambda: {}, permissions=permissions)
        result = pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.authorized_discharge_w, 400)
        self.assertLessEqual(result.plan.targets[0].discharge_w, 400)


class SimulationPipelineTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = SimulationPipeline(local_tz=UTC, reserve_schedule=DEFAULT_WINTER,
                                           policy=BatteryPolicy(), recovery=Recovery())
        self.meter = MeterSnapshot(FRAME.grid, Reading(1000, NOW), None, None, None)
        self.loads = tuple(appliance() if load is Load.WASHER else Appliance(load=load) for load in Load)

    def observe(self, **overrides):
        values = dict(now=NOW, meter=self.meter, assessment=assessment(), fleet=(UNIT,),
                      loads=self.loads, pv=None)
        values.update(overrides)
        return self.pipeline.observe(**values)

    def test_active_appliance_does_not_block_simulated_peak_support(self):
        result = self.observe()
        self.assertIsInstance(result, SimulationResult)
        self.assertEqual(result.batteries.strategy, Strategy.CAPACITY)
        self.assertEqual(result.batteries.targets[0].discharge_w, 500)
        self.assertEqual(result.batteries.proposals, ())
        self.assertEqual(result.coordination.status, "proposal_only")
        self.assertEqual(result.coordination.next_step.public_code, "washer_consumption_notice")

    def test_simulation_uses_batteries_before_appliance_notices(self):
        unit = replace(UNIT, discharge_cutoff=10, capabilities=replace(
            UNIT.capabilities, self_limits=True, zero_discharge=True, zero_charge=True,
            manufacturer_floor=10, native_soc_limits=True,
            discharge_soc=NativeRange(10, 100, 1)))
        self.pipeline._batteries.configure_site(SiteLimits(800, 800))
        result = self.observe(fleet=(unit,))
        self.assertEqual(result.coordination.next_step.step, Step.DISCHARGE)
        self.assertEqual(result.batteries.proposals, (
            Proposal("battery", Setting.DISCHARGE_W, 500),
        ))

    def test_optional_appliance_status_does_not_change_ordinary_battery_decisions(self):
        load_cases = [appliance(), appliance(Operation.WAITING, 0), appliance(Operation.PAUSED, 0),
                      appliance(Operation.IDLE, 0), Appliance(load=Load.WASHER),
                      replace(appliance(), power=Reading(2000, NOW - timedelta(seconds=76)))]
        for load in load_cases:
            with self.subTest(load=load):
                pipeline = SimulationPipeline(local_tz=UTC, reserve_schedule=DEFAULT_WINTER,
                                               policy=BatteryPolicy(), recovery=Recovery())
                for seconds in (0, 10, 20):
                    now = NOW + timedelta(seconds=seconds)
                    result = pipeline.observe(
                        now=now,
                        meter=replace(self.meter, power=Reading(2778, now)),
                        assessment=replace(assessment(Risk.WITHIN_TARGET, predicted=1165),
                                           evidence=EnergyEvidence(200, 202, now, EnergySource.COUNTER)),
                        fleet=(replace(UNIT, ac=Reading(0, now)),), loads=(load,), pv=None,
                    )
                self.assertEqual(result.batteries.strategy, Strategy.SELF_CONSUMPTION)
                self.assertEqual(result.batteries.net_demand_w, 2778)
                self.assertEqual(result.batteries.targets[0].discharge_w, 800)
                self.assertFalse(result.coordination.grid_inhibited)

    def test_retired_load_pause_records_do_not_inhibit_batteries(self):
        stored = {"owners": {"retired_load": {
            "since": NOW.isoformat(), "session": "old-session", "marker": "old-pause",
            "restart_w": 2300,
        }}, "notices": {
            "retired_load_consumption_notice": NOW.isoformat(),
            "washer_consumption_notice": NOW.isoformat(),
        }}
        self.pipeline.restore_ownership(stored)
        result = self.observe(assessment=assessment(Risk.WITHIN_TARGET))
        self.assertEqual(result.coordination.paused, ())
        self.assertFalse(result.coordination.grid_inhibited)
        self.assertEqual(self.pipeline.storage_data()["owners"], {})
        self.assertEqual(self.pipeline.storage_data()["notices"], {
            "washer_consumption_notice": NOW.isoformat(),
        })

    def test_selected_intervention_is_the_only_exposed_battery_proposal(self):
        first = Proposal("battery", Setting.DISCHARGE_W, 300)
        second = Proposal("battery", Setting.CHARGE_W, 0)
        self.pipeline._batteries = Mock()
        self.pipeline._batteries.observe.return_value = BatteryPlan(
            Strategy.CAPACITY, proposals=(first, second)
        )
        self.pipeline._loads = Mock()
        step = SimpleNamespace(native=(first,))
        for status, expected in (("proposal_only", (first,)), ("waiting_reassessment", ())):
            with self.subTest(status=status):
                self.pipeline._loads.observe.return_value = Coordination(status, next_step=step)
                self.assertEqual(self.observe().batteries.proposals, expected)

    def test_grid_inhibition_removes_grid_start_but_preserves_other_proposals(self):
        start = Proposal("battery", Setting.START_GRID, None)
        stop = Proposal("battery", Setting.DISCHARGE_W, 0)
        self.pipeline._batteries = Mock()
        self.pipeline._batteries.observe.return_value = BatteryPlan(
            Strategy.PRESERVE, proposals=(start, stop)
        )
        self.pipeline._loads = Mock()
        self.pipeline._loads.observe.return_value = Coordination("monitoring", grid_inhibited=True)
        result = self.observe(assessment=assessment(Risk.WITHIN_TARGET))
        self.assertEqual(result.batteries.proposals, (stop,))

    def test_ownership_roundtrip_preserves_configured_recovery(self):
        recovery = Recovery(hold_seconds=120)
        self.pipeline.configure(BatteryPolicy(), recovery)
        stored = self.pipeline.storage_data()
        self.pipeline.restore_ownership(stored)
        self.assertEqual(self.pipeline.storage_data(), stored)
        self.assertEqual(self.pipeline._loads.recovery, recovery)

    def test_monitor_keeps_existing_summary_schema_with_separate_results(self):
        result = self.observe()
        state = HemsState(
            meter=self.meter, capacity=assessment(), simulation=result,
            live=LiveControlResult(armed=True), appliances=self.loads, fleet=(UNIT,),
            measured_pv=None, evaluated_at=NOW, last_success=NOW, notices_visible=True,
        )
        monitor = SimulationMonitor()
        monitor.observe(state)
        self.assertIsNone(monitor.latest)
        monitor.observe(replace(state, evaluated_at=NOW + timedelta(minutes=5)))
        fields = monitor.latest.fields
        self.assertEqual(fields["schema"], 1)
        self.assertTrue(fields["simulation_only"])
        self.assertTrue(fields["native_control_armed"])
        self.assertEqual(fields["hypothetical"]["strategy"], Strategy.CAPACITY)
        self.assertEqual(fields["hypothetical"]["proposal_counts"], {"washer_consumption_notice": 1})
        self.assertEqual(fields["measurements"]["grid_w"], 3000)


if __name__ == "__main__":
    unittest.main()
