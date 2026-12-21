"""Behavioral regression tests for live battery planning."""

import support  # noqa: F401
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ha_boundaries import home_assistant_boundaries
from hems.const import CAPACITY_PROTECTION, OFF_PEAK_TOP_UP, TOP_UP_TARGET
from hems.models.battery import (
    Battery, Capabilities, DischargeLimits, FleetPower, FleetSnapshot, NativeRange, available_discharge_power,
    Strategy, WorkMode,
)
from hems.models.readings import MeterSnapshot, Reading
from hems.planning.household import discharge_goal
from hems.control.discharge_allocation import allocate_discharge
from hems.settings import BatteryPolicy, discharge_limits
from hems.planning.capacity import Risk
from hems.models.battery import DischargeCommand
from hems.models.battery import LiveControlResult
from hems.planning.capacity import CapacityAssessment, EnergyEvidence, EnergySource, quarter_at

with home_assistant_boundaries():
    from hems.control.fleet import FleetBMS
NOW = datetime(2026, 12, 11, 12, 5, tzinfo=UTC)
UNIT = Battery(
    key="battery", soc=90, ac=Reading(0.0, NOW), mode=WorkMode.SELF,
    max_charge_w=0, max_discharge_w=0,
    capabilities=Capabilities(
        self_mode=True, discharge_w=NativeRange(0, 800, 1),
        charge_w=NativeRange(0, 800, 1),
    ),
)

@dataclass(frozen=True, slots=True, kw_only=True)
class DischargeScenario:
    now: datetime
    batteries: tuple[Battery, ...]
    grid: Reading[float] | None = None
    counter: Reading[float] | None = Reading(1000, NOW)
    capacity_risk: Risk = Risk.WAITING
    reduction_w: float | None = None
    peak_correction_w: float | None = None
    capacity: CapacityAssessment | None = None

    def request(self, power, options, local_tz=UTC):
        capacity = self.capacity
        if capacity is None:
            capacity = assessment(self.capacity_risk, predicted=None)
            capacity = replace(
                capacity, quarter=quarter_at(self.now), required_reduction_w=self.reduction_w,
                evidence=replace(capacity.evidence, as_of=self.now),
            )
        if self.peak_correction_w is not None:
            capacity = replace(
                capacity, remaining_s=940, predicted_final_w=capacity.target_w + self.peak_correction_w,
            )
        meter = MeterSnapshot(self.grid, self.counter, None, None, None)
        return discharge_goal(self.now, meter, capacity, power, options, local_tz)


FRAME = DischargeScenario(
    now=NOW, batteries=(UNIT,), grid=Reading(3000.0, NOW),
    capacity_risk=Risk.AT_RISK, reduction_w=500,
)
ARMED = {"battery"}
PEAK_RISK = {Risk.AT_RISK, Risk.UNAVOIDABLE}


def evaluate_discharge(frame, armed, limits, policy, *, peak, owned_capacity=frozenset()):
    snapshot = FleetSnapshot(now=frame.now, batteries=frame.batteries)
    power = FleetPower(
        tuple(b.ac for b in frame.batteries),
        tuple(ac for b in frame.batteries if (ac := available_discharge_power(b, frame.now)) is not None),
        bool(owned_capacity),
    )
    goal = frame.request(power, {
        CAPACITY_PROTECTION: peak,
        "peak_soc_reserve": policy.peak_soc_reserve,
        "emergency_soc_reserve": policy.emergency_soc_reserve,
    })
    return allocate_discharge(snapshot, armed, limits, goal, owned_capacity=owned_capacity)


class DischargeHarness:
    """Run the actual fleet dispatch with household scenario inputs and fake executors."""

    def __init__(self, *, options, local_tz, battery_keys=()):
        self.options = options
        self.local_tz = local_tz
        with patch("hems.control.fleet.MarstekTelemetry", return_value=SimpleNamespace(
            names=dict.fromkeys(battery_keys),
        )):
            self.fleet = FleetBMS(
                SimpleNamespace(), battery_keys, recheck_discharge=Mock(), changed=Mock(),
            )

    def frame(self, *, now, capacity, grid, counter, fleet, executor):
        return DischargeScenario(now=now, batteries=fleet, grid=grid, counter=counter, capacity=capacity)

    def setup(self, scenario, executor, top_up):
        if isinstance(executor, FleetBMS):
            fleet = executor
        else:
            fleet = self.fleet
            fleet._native = executor
            fleet._armed = executor.armed
            fleet._owned_support = executor.owned_capacity
            fleet._last_confirmed_w = {
                unit.key: unit.max_discharge_w for unit in scenario.batteries
                if unit.key in executor.owned_capacity
            }
        fleet._top_up = top_up
        return fleet, fleet._fleet_snapshot(scenario.now, scenario.batteries)

    def observe(self, frame, executor, top_up):
        if frame is None:
            frame = DischargeScenario(now=NOW, batteries=())
        fleet, snapshot = self.setup(frame, executor, top_up)
        goal = frame.request(fleet.discharge_power(snapshot), self.options(), self.local_tz) if fleet.discharge_active else None
        return fleet.apply_discharge(snapshot, goal, discharge_limits(self.options()))

    def candidate(self, frame, executor, top_up):
        fleet, snapshot = self.setup(frame, executor, top_up)
        fleet._recheck_discharge = lambda now, power: (
            frame.request(power, self.options(), self.local_tz), discharge_limits(self.options()),
        )
        return fleet._candidate(snapshot)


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
        budget_wh=625, risk=risk,
        evidence=EnergyEvidence(200, 202, NOW, EnergySource.COUNTER),
        predicted_final_w=predicted, required_reduction_w=500,
        remaining_allowed_average_w=2000,
    )


def executor(armed=None):
    class Executor:
        def __init__(self):
            self.armed = set(ARMED if armed is None else armed)
            self.owned_capacity = set()
            self.scheduled = []
            self.busy = False

        @property
        def active(self):
            return bool(self.armed)

        def schedule(self, now, candidate, before):
            self.scheduled.append(candidate)

    return Executor()


TOP_UP = SimpleNamespace(engaged=False, owned_battery_key=None)


class LivePipelineTests(unittest.TestCase):
    def setUp(self):
        self.options = {}
        self.pipeline = DischargeHarness(local_tz=UTC, options=lambda: self.options)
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
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand("battery", 0))
        idle = self.top_up_frame(UNIT, low)
        self.assertIsNone(self.pipeline.candidate(idle, self.executor, TOP_UP))
        full = self.top_up_frame(UNIT, replace(low, soc=47))
        self.assertEqual(self.pipeline.candidate(full, self.executor, TOP_UP),
                         DischargeCommand("battery", 800))

    def test_unavailable_battery_keeps_the_hold_without_preventing_a_stop(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        self.pipeline = DischargeHarness(
            local_tz=UTC, options=lambda: self.options, battery_keys=("battery", "missing"),
        )
        for soc in (90, None):
            with self.subTest(soc=soc):
                frame = self.top_up_frame(replace(UNIT, soc=soc, max_discharge_w=500))
                frame = replace(frame, grid=None)
                self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                                 DischargeCommand("battery", 0))

    def test_top_up_floor_is_the_higher_of_the_two_settings(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        for normal_reserve, floor in ((35, 47), (55, 55)):
            with self.subTest(normal_reserve=normal_reserve):
                self.options["peak_soc_reserve"] = normal_reserve
                frame = self.top_up_frame(replace(UNIT, soc=floor, max_discharge_w=500))
                result = self.pipeline.observe(frame, self.executor, TOP_UP)
                self.assertEqual(result.plan.targets[0].reserve, floor)
                self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                                 DischargeCommand("battery", 0))

    def test_top_up_hold_follows_the_local_window_and_latest_settings(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        self.pipeline = DischargeHarness(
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
                candidate = self.pipeline.candidate(frame, self.executor, TOP_UP)
                self.assertEqual(candidate is None, holds)

        frame = self.top_up_frame(unit)
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, TOP_UP))
        self.options[TOP_UP_TARGET] = 35
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, TOP_UP))
        self.options.update({OFF_PEAK_TOP_UP: False, TOP_UP_TARGET: 47})
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, TOP_UP))

    def test_capacity_protection_can_discharge_below_the_top_up_target(self):
        self.options.update({OFF_PEAK_TOP_UP: True, TOP_UP_TARGET: 47})
        frame = self.top_up_frame(replace(UNIT, soc=16), risk=Risk.AT_RISK)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand("battery", result.plan.targets[0].discharge_w, peak=True))
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.options[CAPACITY_PROTECTION] = False
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, TOP_UP))

    def test_one_evaluation_provides_the_display_plan_and_the_queued_command(self):
        frame = self.frame()
        with patch("hems.control.fleet.allocate_discharge", wraps=allocate_discharge) as evaluate:
            result = self.pipeline.observe(frame, self.executor, TOP_UP)
        evaluate.assert_called_once()
        self.assertTrue(result.armed)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.assertEqual(self.executor.scheduled, [
            DischargeCommand("battery", result.plan.targets[0].discharge_w, peak=True),
        ])

    def test_disabled_management_clears_plan_without_dispatch(self):
        self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.executor.armed.clear()
        self.executor.scheduled.clear()
        result = self.pipeline.observe(None, self.executor, TOP_UP)
        self.assertEqual(result, LiveControlResult())
        self.assertEqual(self.executor.scheduled, [])

    def test_top_up_without_a_known_owned_battery_blocks_dispatch(self):
        frame = self.frame()
        self.assertIsNotNone(self.pipeline.candidate(frame, self.executor, TOP_UP))
        engaged = SimpleNamespace(engaged=True, owned_battery_key=None)
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, engaged))
        result = self.pipeline.observe(frame, self.executor, engaged)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(self.executor.scheduled, [])

    def test_capacity_option_is_read_again_at_final_safety_gate(self):
        frame = self.frame()
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        candidate = self.pipeline.candidate(frame, self.executor, TOP_UP)
        self.assertEqual(candidate, DischargeCommand("battery", 800))
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)

    def test_disabling_peak_protection_can_release_existing_peak_support(self):
        unit = replace(UNIT, soc=15, max_discharge_w=500, ac=Reading(500, NOW))
        self.executor.owned_capacity.add("battery")
        frame = self.frame(fleet=(unit,))
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options["capacity_protection"] = False
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
            DischargeCommand("battery", 0))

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
                result = self.pipeline.observe(frame, self.executor, TOP_UP)
                self.assertEqual(result.plan.strategy, Strategy.DEGRADED)
                self.assertIsNone(self.pipeline.candidate(frame, self.executor, TOP_UP))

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
        fleet, snapshot = self.pipeline.setup(frame, self.executor, TOP_UP)
        self.assertEqual(frame.request(fleet.discharge_power(snapshot), self.options).watts, 2978)
        self.assertEqual(result.plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
            DischargeCommand("battery", 800))

    def test_self_consumption_dispatches_and_keeps_fleet_headroom_at_zero_grid_import(self):
        keys = ('high', 'middle', 'low')
        self.pipeline = DischargeHarness(local_tz=UTC, options=lambda: self.options)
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
            return result.plan, self.pipeline.candidate(frame, self.executor, TOP_UP)

        for seconds in (0, 10, 20):
            plan, candidate = observe(seconds, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertEqual(candidate, DischargeCommand('high', 800))
        fleet = (replace(fleet[0], max_discharge_w=800, ac=Reading(800, NOW)), *fleet[1:])
        plan, candidate = observe(30, 1200, fleet)
        self.assertEqual(candidate, DischargeCommand('middle', 600))
        fleet = (fleet[0], replace(fleet[1], max_discharge_w=600, ac=Reading(400, NOW)), fleet[2])
        plan, candidate = observe(40, 1200, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 600, 0])
        self.assertIsNone(candidate)  # Zero grid import must not remove enabled caps.
        fleet = (replace(fleet[0], ac=Reading(600, NOW)),
                 replace(fleet[1], ac=Reading(0, NOW)), fleet[2])
        plan, candidate = observe(50, 600, fleet)
        self.assertEqual([t.discharge_w for t in plan.targets], [800, 0, 0])
        self.assertEqual(candidate, DischargeCommand('middle', 0))

    def test_peak_support_still_limits_parallel_caps_to_calculated_demand(self):
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, batteries=(first, second), grid=Reading(400, NOW))
        _, candidate = evaluate_discharge(
            frame, {'battery', 'second'}, DischargeLimits(), BatteryPolicy(), peak=True,
        )
        self.assertEqual(candidate, DischargeCommand('second', 400, peak=True))

    def test_ordinary_discharge_uses_fleet_headroom_and_manages_active_peers(self):
        first = replace(UNIT, max_discharge_w=800, ac=Reading(800, NOW))
        second = replace(UNIT, key='second')
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        batteries=(first, second), grid=Reading(400, NOW))
        _, candidate = evaluate_discharge(
            frame, {'battery', 'second'}, DischargeLimits(), BatteryPolicy(), peak=False,
        )
        self.assertEqual(candidate, DischargeCommand('second', 600))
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
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand("battery", 0))

    def test_fixed_reserve_stops_ordinary_support_but_allows_peak_support(self):
        # Old settings must not prevent a 250 W base load using the overnight charge.
        self.options.update(winter_preservation=False, winter_profile={'invalid': True},
                            discharge_threshold_w=3000, discharge_hysteresis_w=50)
        within = assessment(Risk.WITHIN_TARGET, predicted=1000)
        unit = replace(UNIT, soc=50)
        frame = self.frame(grid=Reading(250, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.reserve, 20)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP), DischargeCommand('battery', 450))
        unit = replace(unit, soc=20, max_discharge_w=450, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP), DischargeCommand('battery', 0))
        unit = replace(unit, max_discharge_w=0, ac=Reading(0, NOW))
        frame = self.frame(grid=Reading(3000, NOW), fleet=(unit,))
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(result.plan.targets[0].reserve, 10)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand('battery', result.plan.targets[0].discharge_w, peak=True))
        self.assertGreater(result.plan.targets[0].discharge_w, 0)
        self.executor.owned_capacity.add('battery')
        unit = replace(unit, soc=15, max_discharge_w=500, ac=Reading(250, NOW))
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand('battery', 0, peak=True))

        self.executor.owned_capacity.clear()
        frame = self.frame(grid=Reading(0, NOW), fleet=(unit,), capacity=within)
        result = self.pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(result.plan.strategy, Strategy.PRESERVE)
        self.assertEqual(self.pipeline.candidate(frame, self.executor, TOP_UP), DischargeCommand('battery', 0))

    def test_updated_reserve_is_checked_again_before_dispatch(self):
        frame = self.frame(grid=Reading(250, NOW), fleet=(replace(UNIT, soc=30),),
                           capacity=assessment(Risk.WITHIN_TARGET, predicted=1000))
        self.pipeline.observe(frame, self.executor, TOP_UP)
        self.options['peak_soc_reserve'] = 35
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, TOP_UP))

    def test_peak_support_is_retained_within_target_only_when_owned(self):
        within = assessment(Risk.WITHIN_TARGET, predicted=2400)
        self.assertEqual(self.pipeline.observe(self.frame(capacity=within), self.executor, TOP_UP)
                         .plan.strategy, Strategy.SELF_CONSUMPTION)
        self.executor.owned_capacity.add("battery")
        frame = self.frame(capacity=within)
        self.assertEqual(self.pipeline.observe(frame, self.executor, TOP_UP).plan.strategy,
                         Strategy.CAPACITY)
        self.assertIsNone(self.pipeline.candidate(frame, self.executor, TOP_UP))

    def test_result_uses_authority_after_executor_disarms(self):
        self.executor.schedule = Mock(side_effect=lambda *args: self.executor.armed.clear())
        result = self.pipeline.observe(self.frame(), self.executor, TOP_UP)
        self.assertEqual(result, LiveControlResult())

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
                        pipeline = DischargeHarness(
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
                        top_up = SimpleNamespace(engaged=recovering, owned_battery_key=bad if recovering else None)
                        capacity = replace(assessment(), predicted_final_w=None,
                                           required_reduction_w=2400)
                        received = {}
                        for _ in range(size + 1):
                            frame = pipeline.frame(now=NOW, capacity=capacity,
                                grid=Reading(5000, NOW), counter=Reading(1000, NOW),
                                fleet=tuple(fleet.values()), executor=native)
                            pipeline.observe(frame, native, top_up)
                            candidate = pipeline.candidate(frame, native, top_up)
                            if candidate is None:
                                break
                            self.assertTrue(candidate.peak)
                            self.assertNotEqual(candidate.battery, bad)
                            self.assertEqual(candidate.watts, 400)
                            received[candidate.battery] = candidate.watts
                            fleet[candidate.battery] = replace(fleet[candidate.battery],
                                max_discharge_w=candidate.watts, ac=Reading(candidate.watts, NOW))
                        self.assertEqual(set(received), set(keys) - {bad})
                        self.assertLessEqual(sum(received.values()) + (800 if failure == 'offline' else 0),
                                             2400)

    def test_partial_capacity_preserves_unit_reserves_cutoffs_and_site_ceiling(self):
        keys = ('offline', 'small', 'low_soc', 'cutoff', 'other')
        limits = {"site_w": 1300, "unit_w": {"small": 450}}
        pipeline = DischargeHarness(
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
            candidate = pipeline.candidate(frame, native, TOP_UP)
            if candidate is None:
                break
            self.assertTrue(candidate.peak)
            received[candidate.battery] = candidate.watts
            fleet[candidate.battery] = replace(fleet[candidate.battery],
                max_discharge_w=candidate.watts, ac=Reading(candidate.watts, NOW))
        self.assertEqual(received, {'small': 350, 'other': 150})
        self.assertEqual(sum(received.values()) + 800, 1300)

    def test_capacity_accounts_for_configured_battery_missing_from_telemetry(self):
        pipeline = DischargeHarness(
            local_tz=UTC, options=lambda: {"discharge_limits": {"site_w": 1300}},
            battery_keys=("battery", "missing"))
        frame = pipeline.frame(now=NOW, capacity=replace(assessment(), predicted_final_w=None),
            grid=Reading(3000, NOW), counter=Reading(1000, NOW), fleet=(UNIT,),
            executor=self.executor)
        pipeline.observe(frame, self.executor, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, self.executor, TOP_UP),
                         DischargeCommand('battery', 500, peak=True))

    def test_unaligned_battery_does_not_veto_fresh_capacity_peers(self):
        keys = ('old', 'fresh', 'other')
        pipeline = DischargeHarness(local_tz=UTC, options=lambda: {}, battery_keys=keys)
        native = executor(keys)
        fleet = (replace(UNIT, key='old', ac=Reading(0, NOW - timedelta(seconds=24))),
                 replace(UNIT, key='fresh'), replace(UNIT, key='other'))
        frame = pipeline.frame(now=NOW,
            capacity=replace(assessment(), predicted_final_w=None, required_reduction_w=2400),
            grid=Reading(5000, NOW - timedelta(seconds=10)), counter=Reading(1000, NOW),
            fleet=fleet, executor=native)
        pipeline.observe(frame, native, TOP_UP)
        self.assertEqual(pipeline.candidate(frame, native, TOP_UP),
                         DischargeCommand('fresh', 800, peak=True))


if __name__ == "__main__":
    unittest.main()
