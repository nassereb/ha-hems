"""Behavioral regression tests for live battery planning."""

import support  # noqa: F401
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from hems.const import CAPACITY_PROTECTION, OFF_PEAK_TOP_UP, TOP_UP_TARGET
from hems.models.battery import (
    Battery, Capabilities, FleetSnapshot, NativeRange,
    Strategy, WorkMode,
)
from hems.models.readings import Reading
from hems.planning.live_battery import evaluate_discharge
from hems.settings import BatteryPolicy, DischargeLimits
from hems.planning.capacity import Risk
from hems.control.live import LiveControlPipeline
from hems.models.battery import Proposal, Setting
from hems.models.state import LiveControlResult
from hems.planning.capacity import CapacityAssessment, EnergyEvidence, EnergySource, quarter_at

NOW = datetime(2026, 12, 11, 12, 5, tzinfo=UTC)
UNIT = Battery(
    key="battery", soc=90, ac=Reading(0.0, NOW), mode=WorkMode.SELF,
    max_charge_w=0, max_discharge_w=0,
    capabilities=Capabilities(
        self_mode=True, discharge_w=NativeRange(0, 800, 1),
        charge_w=NativeRange(0, 800, 1),
    ),
)
FRAME = FleetSnapshot(
    now=NOW, batteries=(UNIT,), grid=Reading(3000.0, NOW),
    capacity_risk=Risk.AT_RISK, reduction_w=500,
)
ARMED = {"battery"}


class ExistingPolicyTests(unittest.TestCase):
    def test_live_supports_peak(self):
        plan, _ = evaluate_discharge(FRAME, ARMED, DischargeLimits(), BatteryPolicy(), peak=True)
        self.assertEqual(plan.strategy, Strategy.CAPACITY)
        self.assertEqual(plan.targets[0].discharge_w, 500)

    def test_peak_support_cannot_increase_once_forecast_is_within_target(self):
        unit = replace(UNIT, max_discharge_w=300, ac=Reading(300, NOW))
        frame = replace(FRAME, batteries=(unit,), capacity_risk=Risk.WITHIN_TARGET,
                        peak_correction_w=200)
        plan, candidate = evaluate_discharge(
            frame, ARMED, DischargeLimits(), BatteryPolicy(), peak=True, owned_capacity=ARMED,
        )
        self.assertEqual(plan.targets[0].discharge_w, 500)
        self.assertIsNone(candidate)

    def test_low_soc_blocks_peak_support(self):
        frame = replace(FRAME, batteries=(replace(UNIT, soc=10),))
        _, candidate = evaluate_discharge(frame, ARMED, DischargeLimits(), BatteryPolicy(), peak=True)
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
    obj = SimpleNamespace(armed=set(ARMED if armed is None else armed),
                          owned_capacity=set())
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


TOP_UP = SimpleNamespace(temporary_charge_limit=None, temporary_manual_battery=None,
                         owned_battery_key=None)


class LivePipelineTests(unittest.TestCase):
    def setUp(self):
        self.options = {}
        self.pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: self.options)
        self.executor = executor()

    def frame(self, **overrides):
        values = dict(now=NOW, capacity=assessment(), grid=FRAME.grid,
                      counter=Reading(1000, NOW), fleet=(UNIT,),
                      executor=self.executor)
        values.update(overrides)
        return self.pipeline.frame(**values)

    def top_up_frame(self, *units, now=NOW.replace(hour=22), risk=Risk.WITHIN_TARGET):
        capacity = assessment(risk, predicted=2000 if risk is Risk.WITHIN_TARGET else 2800)
        return self.frame(
            now=now, grid=Reading(1200, now), counter=Reading(1000, now),
            capacity=replace(capacity, quarter=quarter_at(now), evidence=replace(capacity.evidence, as_of=now)),
            fleet=tuple(replace(b, ac=Reading(0, now)) for b in units),
        )

    def test_enabled_top_up_closes_existing_ordinary_caps_between_steps(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        self.executor.armed.add("low")
        low = replace(UNIT, key="low", soc=46)
        frame = self.top_up_frame(replace(UNIT, max_discharge_w=500), low)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertTrue(all(t.discharge_w == 0 for t in result.plan.targets))
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False),
                         (Proposal("battery", Setting.DISCHARGE_W, 0), False))
        idle = self.top_up_frame(UNIT, low)
        self.assertIsNone(self.pipeline.candidate(idle, self.executor, top_up_engaged=False))
        full = self.top_up_frame(UNIT, replace(low, soc=47))
        self.assertEqual(self.pipeline.candidate(full, self.executor, top_up_engaged=False),
                         (Proposal("battery", Setting.DISCHARGE_W, 800), False))

    def test_unavailable_battery_keeps_the_hold_without_preventing_a_stop(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        self.pipeline = LiveControlPipeline(
            local_tz=UTC, options=lambda: self.options, battery_keys=("battery", "missing"),
        )
        for soc in (90, None):
            with self.subTest(soc=soc):
                frame = self.top_up_frame(replace(UNIT, soc=soc, max_discharge_w=500))
                frame = replace(frame, grid=None, capacity_risk=Risk.STALE)
                self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False),
                                 (Proposal("battery", Setting.DISCHARGE_W, 0), False))

    def test_top_up_floor_is_the_higher_of_the_two_settings(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        for normal_reserve, floor in ((35, 47), (55, 55)):
            with self.subTest(normal_reserve=normal_reserve):
                self.options["peak_soc_reserve"] = normal_reserve
                frame = self.top_up_frame(replace(UNIT, soc=floor, max_discharge_w=500))
                result = self.pipeline.observe(frame, self.executor, TOP_UP)
                self.assertEqual(result.plan.targets[0].reserve, floor)
                self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False),
                                 (Proposal("battery", Setting.DISCHARGE_W, 0), False))

    def test_top_up_hold_follows_the_local_window_and_latest_settings(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        self.pipeline = LiveControlPipeline(
            local_tz=timezone(timedelta(hours=1)), options=lambda: self.options,
        )
        unit = replace(UNIT, soc=41)
        friday = NOW
        monday = NOW + timedelta(days=3)
        for now, holds in (
            (friday.replace(hour=20, minute=59), False),
            (friday.replace(hour=21, minute=0), True),
            (friday + timedelta(days=1), True),
            (monday.replace(hour=5, minute=59, second=45), True),
            (monday.replace(hour=6, minute=0), False),
        ):
            with self.subTest(now=now):
                frame = self.top_up_frame(unit, now=now)
                candidate = self.pipeline.candidate(frame, self.executor, top_up_engaged=False)
                self.assertEqual(candidate is None, holds)

        frame = self.top_up_frame(unit)
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))
        self.options[TOP_UP_TARGET] = 35
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))
        self.options.update({OFF_PEAK_TOP_UP: False, TOP_UP_TARGET: 47})
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))

    def test_capacity_protection_can_discharge_below_the_top_up_target(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        frame = self.top_up_frame(replace(UNIT, soc=16), risk=Risk.AT_RISK)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False),
                         (Proposal("battery", Setting.DISCHARGE_W, result.plan.targets[0].discharge_w), True))
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.options[CAPACITY_PROTECTION] = False
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))

    def test_live_peak_plan_is_available_during_executor_callback(self):
        candidates = []
        self.executor.on_observe = lambda frame: candidates.append(
            self.pipeline.candidate(frame, self.executor, top_up_engaged=False)
        )
        frame = self.frame()
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertTrue(result.armed)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.assertEqual(candidates[0], (
            Proposal("battery", Setting.DISCHARGE_W, result.plan.targets[0].discharge_w),
            True,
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
                                 temporary_manual_battery="battery", owned_battery_key=None)
        frame = self.frame()
        self.pipeline.observe(frame, self.executor, top_up)
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=False))
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, top_up_engaged=True))
        self.assertEqual(self.executor.observed[0][1], {
            "temporary_charge_limit": top_up.temporary_charge_limit,
            "temporary_manual_battery": top_up.temporary_manual_battery,
        })

    def test_capacity_option_is_read_again_at_final_safety_gate(self):
        frame = self.frame()
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        candidate = self.pipeline.candidate(frame, self.executor, top_up_engaged=False)
        self.assertEqual(candidate, (Proposal("battery", Setting.DISCHARGE_W, 800), False))
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)

    def test_disabling_peak_protection_can_release_existing_peak_support(self):
        unit = replace(UNIT, soc=15, max_discharge_w=500, ac=Reading(500, NOW))
        self.executor.owned_capacity.add("battery")
        frame = self.frame(fleet=(unit,))
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal("battery", Setting.DISCHARGE_W, 0), False,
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
            Proposal("battery", Setting.DISCHARGE_W, 800), False,
        ))

    def test_self_consumption_dispatches_and_keeps_fleet_headroom_at_zero_grid_import(self):
        keys = ('high', 'middle', 'low')
        self.pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: self.options)
        self.executor = executor(keys)
        fleet = tuple(replace(UNIT, key=key, soc=soc) for key, soc in zip(keys, (95, 90, 85)))

        def observe(seconds, demand, fleet):
            now = NOW + timedelta(seconds=seconds)
            capacity = assessment(Risk.WITHIN_TARGET, predicted=1200)
            frame = self.frame(
                now=now, capacity=replace(capacity, evidence=replace(capacity.evidence, as_of=now)),
                grid=Reading(demand - sum(b.ac.value for b in fleet), now), counter=Reading(1000, now),
                fleet=tuple(replace(b, ac=Reading(b.ac.value, now)) for b in fleet))
            result = self.pipeline.observe(frame, self.executor, TOP_UP)
            return result.plan, self.pipeline.candidate(frame, self.executor, top_up_engaged=False)

        for seconds in (0, 10, 20):
            plan, candidate = observe(seconds, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertEqual(candidate, (Proposal('high', Setting.DISCHARGE_W, 800), False))
        fleet = (replace(fleet[0], max_discharge_w=800, ac=Reading(800, NOW)), *fleet[1:])
        plan, candidate = observe(30, 1200, fleet)
        self.assertEqual(candidate, (Proposal('middle', Setting.DISCHARGE_W, 600), False))
        fleet = (fleet[0], replace(fleet[1], max_discharge_w=600, ac=Reading(400, NOW)), fleet[2])
        plan, candidate = observe(40, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertIsNone(candidate)  # Zero grid import must not remove enabled caps.
        fleet = (replace(fleet[0], ac=Reading(600, NOW)),
                 replace(fleet[1], ac=Reading(0, NOW)), fleet[2])
        plan, candidate = observe(50, 600, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 0, 0])
        self.assertEqual(candidate, (Proposal('middle', Setting.DISCHARGE_W, 0), False))

    def test_peak_support_still_limits_parallel_caps_to_calculated_demand(self):
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, batteries=(first, second), grid=Reading(400, NOW))
        _, candidate = evaluate_discharge(
            frame, {'battery', 'second'}, DischargeLimits(), BatteryPolicy(), peak=True,
        )
        self.assertEqual(candidate, Proposal('second', Setting.DISCHARGE_W, 400))

    def test_ordinary_discharge_uses_fleet_headroom_and_manages_active_peers(self):
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        batteries=(first, second), grid=Reading(400, NOW))
        _, candidate = evaluate_discharge(
            frame, {'battery', 'second'}, DischargeLimits(), BatteryPolicy(), peak=False,
        )
        self.assertEqual(candidate, Proposal('second', Setting.DISCHARGE_W, 600))
        _, candidate = evaluate_discharge(
            frame, {'second'}, DischargeLimits(), BatteryPolicy(), peak=False,
        )
        self.assertIsNone(candidate)

    def test_solar_uses_native_charging_without_a_hems_charge_command(self):
        unit = replace(UNIT, ac=Reading(-2500, NOW), max_charge_w=2500, max_discharge_w=600)
        frame = self.frame(fleet=(unit,), grid=Reading(0, NOW),
                           capacity=assessment(Risk.WITHIN_TARGET))
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.SOLAR)
        self.assertIs(frame.batteries[0], unit)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False),
                         (Proposal("battery", Setting.DISCHARGE_W, 0), False))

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
            Proposal('battery', Setting.DISCHARGE_W, 450), False))
        unit = replace(unit, soc=20, max_discharge_w=450, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), False))
        unit = replace(unit, max_discharge_w=0, ac=Reading(0, NOW))
        frame = self.frame(grid=Reading(3000, NOW), fleet=(unit,))
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(result.plan.targets[0].reserve, 10)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, result.plan.targets[0].discharge_w), True))
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.executor.owned_capacity.add('battery')
        unit = replace(unit, soc=15, max_discharge_w=500, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), True))

        self.executor.owned_capacity.clear()
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, top_up_engaged=False), (
            Proposal('battery', Setting.DISCHARGE_W, 0), False))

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

    def test_retained_site_limit_constrains_dispatch(self):
        self.options["discharge_limits"] = {"site_w": 400}
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.authorized_discharge_w, 400)
        self.assertLessEqual(result.plan.targets[0].discharge_w, 400)

    def test_capacity_isolates_any_unavailable_battery_for_any_fleet_size(self):
        for size in (1, 2, 3, 5):
            for bad_index in range(size):
                for failure in ('offline', 'missing_ac', 'stale_ac', 'top_up_recovery', 'top_up_charging'):
                    with self.subTest(size=size, bad_index=bad_index, failure=failure):
                        keys = tuple(f'unit_{index}' for index in range(size))
                        bad = keys[bad_index]
                        limits = {"unit_w": dict.fromkeys(keys, 400)}
                        pipeline = LiveControlPipeline(
                            local_tz=UTC, options=lambda: {"discharge_limits": limits}, battery_keys=keys)
                        native = executor(keys)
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
                                fleet=tuple(fleet.values()), executor=native)
                            pipeline.observe(frame, native, top_up)
                            candidate = pipeline.candidate(frame, native,
                                top_up_engaged=recovering,
                                top_up_battery=top_up.owned_battery_key)
                            if candidate is None:
                                break
                            proposal, peak = candidate
                            self.assertTrue(peak)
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
        limits = {"site_w": 1300, "unit_w": {"small": 450}}
        pipeline = LiveControlPipeline(
            local_tz=UTC, options=lambda: {"discharge_limits": limits}, battery_keys=keys)
        native = executor(keys)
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
                fleet=tuple(fleet.values()), executor=native)
            pipeline.observe(frame, native, TOP_UP)
            candidate = pipeline.candidate(frame, native, top_up_engaged=False)
            if candidate is None:
                break
            proposal, peak = candidate
            self.assertTrue(peak)
            received[proposal.battery] = proposal.value
            fleet[proposal.battery] = replace(fleet[proposal.battery],
                max_discharge_w=proposal.value, ac=Reading(proposal.value, NOW))
        self.assertEqual(received, {'small': 350, 'other': 150})
        self.assertEqual(sum(received.values()) + 800, 1300)

    def test_capacity_accounts_for_configured_battery_missing_from_telemetry(self):
        pipeline = LiveControlPipeline(
            local_tz=UTC, options=lambda: {"discharge_limits": {"site_w": 1300}},
            battery_keys=("battery", "missing"))
        frame = pipeline.frame(now=NOW, capacity=replace(assessment(), predicted_final_w=None),
            grid=Reading(3000, NOW), counter=Reading(1000, NOW), fleet=(UNIT,),
            executor=self.executor)
        pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, self.executor, top_up_engaged=False),
                         (Proposal('battery', Setting.DISCHARGE_W, 500), True))

    def test_unaligned_battery_does_not_veto_fresh_capacity_peers(self):
        keys = ('old', 'fresh', 'other')
        pipeline = LiveControlPipeline(local_tz=UTC, options=lambda: {}, battery_keys=keys)
        native = executor(keys)
        fleet = (replace(UNIT, key='old', ac=Reading(0, NOW - timedelta(seconds=24))),
                 replace(UNIT, key='fresh'), replace(UNIT, key='other'))
        frame = pipeline.frame(now=NOW,
            capacity=replace(assessment(), predicted_final_w=None, required_reduction_w=2400),
            grid=Reading(5000, NOW - timedelta(seconds=10)), counter=Reading(1000, NOW),
            fleet=fleet, executor=native)
        pipeline.observe(frame, native, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, native, top_up_engaged=False),
                         (Proposal('fresh', Setting.DISCHARGE_W, 800), True))


if __name__ == "__main__":
    unittest.main()
