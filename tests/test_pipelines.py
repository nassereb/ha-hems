"""Behavioral regression tests for live battery planning."""

import support  # noqa: F401
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import unittest

from hems.models.battery import (
    Battery, Capabilities, FleetSnapshot, NativeRange,
    SiteLimits, Strategy, Target, WorkMode,
)
from hems.models.readings import Reading
from hems.planning.live_battery import LiveBatteryPlanner
from hems.planning.capacity import Risk
from hems.control.permissions import Control, Permission
from hems.control.safety import live_stage
from hems.control.live import LiveControlPipeline
from hems.models.battery import Proposal, Setting
from hems.models.state import LiveControlResult
from hems.planning.capacity import CapacityAssessment, EnergyEvidence, EnergySource, quarter_at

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
    def test_live_supports_peak(self):
        live = LiveBatteryPlanner(local_tz=UTC, site=SiteLimits(800, 800))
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
            local_tz=UTC,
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
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)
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
            self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual(result.plan.net_demand_w, 2778)
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal("battery", Setting.DISCHARGE_W, 800), Control.DISCHARGE,
        ))

    def test_self_consumption_dispatches_and_keeps_fleet_headroom_at_zero_grid_import(self):
        keys = ('high', 'middle', 'low')
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=2400)
        self.pipeline = LiveControlPipeline(
            local_tz=UTC, options=lambda: self.options,
            permissions={key: proof for key in keys})
        self.executor = executor({key: ARMED['battery'] for key in keys})
        fleet = tuple(replace(UNIT, key=key, soc=soc) for key, soc in zip(keys, (95, 90, 85)))

        def observe(seconds, demand, fleet):
            now = NOW + timedelta(seconds=seconds)
            capacity = assessment(Risk.WITHIN_TARGET, predicted=1200)
            frame = self.frame(
                now=now, capacity=replace(capacity, evidence=replace(capacity.evidence, as_of=now)),
                grid=Reading(demand - sum(b.ac.value for b in fleet), now),
                fleet=tuple(replace(b, ac=Reading(b.ac.value, now)) for b in fleet))
            result = self.pipeline.observe(frame, self.executor, TOP_UP)
            return result.plan, self.pipeline.candidate(frame, self.executor, top_up_engaged=False)

        for seconds in (0, 10, 20):
            plan, candidate = observe(seconds, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertEqual(candidate, (Proposal('high', Setting.DISCHARGE_W, 800), Control.DISCHARGE))
        fleet = (replace(fleet[0], max_discharge_w=800, ac=Reading(800, NOW)), *fleet[1:])
        plan, candidate = observe(30, 1200, fleet)
        self.assertEqual(candidate, (Proposal('middle', Setting.DISCHARGE_W, 600), Control.DISCHARGE))
        fleet = (fleet[0], replace(fleet[1], max_discharge_w=600, ac=Reading(400, NOW)), fleet[2])
        plan, candidate = observe(40, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertIsNone(candidate)  # Zero grid import must not remove enabled caps.
        fleet = (replace(fleet[0], ac=Reading(600, NOW)),
                 replace(fleet[1], ac=Reading(0, NOW)), fleet[2])
        plan, candidate = observe(50, 600, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 0, 0])
        self.assertEqual(candidate, (Proposal('middle', Setting.DISCHARGE_W, 0), Control.DISCHARGE))

    def test_peak_support_still_limits_parallel_caps_to_calculated_demand(self):
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=2400)
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, batteries=(first, second), grid=Reading(400, NOW))
        targets = (Target('battery', 10, discharge_w=800), Target('second', 10, discharge_w=800))
        self.assertEqual(live_stage(
            frame, targets, {'battery': proof, 'second': proof},
            {'battery': ARMED['battery'], 'second': ARMED['battery']}, {}, set(),
            ordinary_reserve=70),
            (Proposal('second', Setting.DISCHARGE_W, 400), Control.CAPACITY))

    def test_safety_gate_does_not_add_headroom_per_parallel_battery(self):
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=2400)
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        batteries=(first, second), grid=Reading(400, NOW))
        targets = (Target('battery', 70, discharge_w=800), Target('second', 70, discharge_w=800))
        self.assertEqual(live_stage(
            frame, targets, {'battery': proof, 'second': proof},
            {'battery': ARMED['battery'], 'second': ARMED['battery']}, {}, set(),
            ordinary_reserve=70),
            (Proposal('second', Setting.DISCHARGE_W, 600), Control.DISCHARGE))

    def test_capability_proof_does_not_mutate_raw_telemetry(self):
        frame = self.frame()
        self.assertFalse(UNIT.capabilities.self_limits)
        self.assertEqual(frame.batteries[0].capabilities.owner_capacity_floor, 10)
        self.assertIsNone(frame.batteries[0].capabilities.manufacturer_floor)
        self.assertIsNot(frame.batteries[0], UNIT)

    def test_fixed_reserve_stops_ordinary_support_but_allows_peak_support(self):
        # Old settings must not prevent a 250 W base load using the overnight charge.
        self.options.update(winter_preservation=False, winter_profile={'invalid': True},
                            discharge_threshold_w=3000, discharge_hysteresis_w=50)
        within = assessment(Risk.WITHIN_TARGET, predicted=1000)
        unit = replace(UNIT, soc=50)
        frame = self.frame(grid=Reading(250, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.reserve, 20)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 450), Control.DISCHARGE))
        unit = replace(unit, soc=20, max_discharge_w=450, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), Control.DISCHARGE))
        unit = replace(unit, max_discharge_w=0, ac=Reading(0, NOW))
        frame = self.frame(grid=Reading(3000, NOW), fleet=(unit,))
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(result.plan.targets[0].reserve, 10)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, result.plan.targets[0].discharge_w), Control.CAPACITY))
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.executor.owned_capacity.add('battery')
        unit = replace(unit, soc=15, max_discharge_w=500, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), Control.CAPACITY))

        self.executor.owned_capacity.clear()
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), Control.DISCHARGE))

    def test_updated_reserve_is_checked_again_before_dispatch(self):
        frame = self.frame(grid=Reading(250, NOW), fleet=(replace(UNIT, soc=30),),
                           capacity=assessment(Risk.WITHIN_TARGET, predicted=1000))
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options['peak_soc_reserve'] = 35
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))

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
        pipeline = LiveControlPipeline(local_tz=UTC,
                                       options=lambda: {}, permissions=permissions)
        result = pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.authorized_discharge_w, 400)
        self.assertLessEqual(result.plan.targets[0].discharge_w, 400)

    def test_capacity_isolates_any_unavailable_battery_for_any_fleet_size(self):
        for size in (1, 2, 3, 5):
            for bad_index in range(size):
                for failure in ('offline', 'missing_ac', 'stale_ac', 'top_up_recovery', 'top_up_charging'):
                    with self.subTest(size=size, bad_index=bad_index, failure=failure):
                        keys = tuple(f'unit_{index}' for index in range(size))
                        bad = keys[bad_index]
                        proof = replace(PROOF, owner_parallel_cap=True,
                                        unit_discharge_w=400, site_discharge_w=2400)
                        pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: {},
                                                       permissions={key: proof for key in keys})
                        native = executor({key: ARMED['battery'] for key in keys})
                        fleet = {key: replace(UNIT, key=key) for key in keys}
                        if failure == 'offline':
                            fleet[bad] = Battery(key=bad, capabilities=Capabilities())
                        elif failure == 'missing_ac':
                            fleet[bad] = replace(fleet[bad], ac=None)
                        elif failure == 'stale_ac':
                            fleet[bad] = replace(fleet[bad], ac=Reading(800, NOW - timedelta(seconds=26)))
                        else:
                            # The owned unit looks fully ready; only its lock
                            # distinguishes it from a discharge candidate.
                            fleet[bad] = replace(fleet[bad], soc=99)
                            if failure == 'top_up_charging':
                                fleet[bad] = replace(fleet[bad], ac=Reading(-800, NOW))
                        recovering = failure.startswith('top_up_')
                        top_up = SimpleNamespace(temporary_charge_limit=None,
                            temporary_manual_battery=None,
                            owned_battery_key=bad if recovering else None)
                        capacity = replace(assessment(), predicted_final_w=None,
                                           required_reduction_w=2400)
                        received = {}
                        for _ in range(size + 1):
                            frame = pipeline.frame(now=NOW, capacity=capacity,
                                grid=Reading(5000, NOW), counter=Reading(1000, NOW),
                                fleet=tuple(fleet.values()), pv=None, executor=native)
                            pipeline.observe(frame, native, top_up)
                            candidate = pipeline.candidate(frame, native,
                                top_up_engaged=recovering,
                                top_up_battery=top_up.owned_battery_key)
                            if candidate is None:
                                break
                            proposal, scope = candidate
                            self.assertIs(scope, Control.CAPACITY)
                            self.assertNotEqual(proposal.battery, bad)
                            self.assertEqual(proposal.value, 400)
                            received[proposal.battery] = proposal.value
                            fleet[proposal.battery] = replace(fleet[proposal.battery],
                                max_discharge_w=proposal.value, ac=Reading(proposal.value, NOW))
                        self.assertEqual(set(received), set(keys) - {bad})
                        self.assertLessEqual(sum(received.values()) + (800 if failure == 'offline' else 0),
                                             2400)

    def test_partial_capacity_preserves_unit_reserves_cutoffs_and_site_ceiling(self):
        keys = ('offline', 'small', 'low_soc', 'cutoff', 'other')
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=1300)
        permissions = {key: proof for key in keys}
        permissions['small'] = replace(proof, unit_discharge_w=450)
        pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: {}, permissions=permissions)
        native = executor({key: ARMED['battery'] for key in keys})
        fleet = {
            'offline': Battery(key='offline', capabilities=Capabilities()),
            'small': replace(UNIT, key='small', soc=90, capabilities=replace(
                UNIT.capabilities, discharge_w=NativeRange(0, 350, 50))),
            'low_soc': replace(UNIT, key='low_soc', soc=12),
            'cutoff': replace(UNIT, key='cutoff', soc=99, discharge_cutoff=100,
                              capabilities=replace(UNIT.capabilities, discharge_soc=NativeRange(10, 100, 1))),
            'other': replace(UNIT, key='other', soc=50),
        }
        received = {}
        for _ in range(4):
            frame = pipeline.frame(now=NOW,
                capacity=replace(assessment(), predicted_final_w=None, required_reduction_w=2400),
                grid=Reading(5000, NOW), counter=Reading(1000, NOW),
                fleet=tuple(fleet.values()), pv=None, executor=native)
            pipeline.observe(frame, native, TOP_UP)
            candidate = pipeline.candidate(frame, native, top_up_engaged=False)
            if candidate is None:
                break
            proposal, scope = candidate
            self.assertIs(scope, Control.CAPACITY)
            received[proposal.battery] = proposal.value
            fleet[proposal.battery] = replace(fleet[proposal.battery],
                max_discharge_w=proposal.value, ac=Reading(proposal.value, NOW))
        self.assertEqual(received, {'small': 350, 'other': 150})
        self.assertEqual(sum(received.values()) + 800, 1300)

    def test_capacity_accounts_for_configured_battery_missing_from_telemetry(self):
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=1300)
        pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: {},
                                       permissions={'battery': proof, 'missing': proof})
        frame = pipeline.frame(now=NOW, capacity=replace(assessment(), predicted_final_w=None),
            grid=Reading(3000, NOW), counter=Reading(1000, NOW), fleet=(UNIT,),
            pv=None, executor=self.executor)
        pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, self.executor, top_up_engaged=False),
                         (Proposal('battery', Setting.DISCHARGE_W, 500), Control.CAPACITY))

    def test_unaligned_battery_does_not_veto_fresh_capacity_peers(self):
        keys = ('old', 'fresh', 'other')
        proof = replace(PROOF, owner_parallel_cap=True, site_discharge_w=2400)
        pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: {},
                                       permissions={key: proof for key in keys})
        native = executor({key: ARMED['battery'] for key in keys})
        fleet = (replace(UNIT, key='old', ac=Reading(0, NOW - timedelta(seconds=24))),
                 replace(UNIT, key='fresh'), replace(UNIT, key='other'))
        frame = pipeline.frame(now=NOW,
            capacity=replace(assessment(), predicted_final_w=None, required_reduction_w=2400),
            grid=Reading(5000, NOW - timedelta(seconds=10)), counter=Reading(1000, NOW),
            fleet=fleet, pv=None, executor=native)
        pipeline.observe(frame, native, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, native, top_up_engaged=False),
                         (Proposal('fresh', Setting.DISCHARGE_W, 800), Control.CAPACITY))


if __name__ == "__main__":
    unittest.main()
