"""Regression coverage for the distinct simulation and live battery policies."""

import support  # noqa: F401
from dataclasses import replace
from datetime import timedelta
import unittest

from test_pipelines import NOW, UNIT, FRAME
from hems.models.battery import EvState, NativeRange, SiteLimits, Strategy
from hems.models.readings import Reading
from hems.planning.capacity import Risk
from hems.planning.simulation_battery import SimulationBatteryPlanner
from hems.planning.live_battery import LiveBatteryPlanner
from hems.settings import BatteryPolicy, UnitCaps


PLANNERS = (SimulationBatteryPlanner, LiveBatteryPlanner)
SITE = SiteLimits(discharge_w=2400, charge_w=7500, shared_p1=True)


def fresh(frame, now):
    return replace(frame, now=now, grid=Reading(frame.grid.value, now), batteries=tuple(
        replace(unit, ac=Reading(unit.ac.value, now)) for unit in frame.batteries
    ))


class BatteryPlannerTests(unittest.TestCase):
    def planner(self, kind, **kwargs):
        return kind(local_tz=NOW.tzinfo, site=SITE, **kwargs)

    def test_only_live_uses_ev_correction_after_peak_has_returned_within_target(self):
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, ev_peak_correction_w=0)
        self.assertEqual(self.planner(SimulationBatteryPlanner).observe(frame).strategy,
                         Strategy.EV_PRIORITY)
        self.assertEqual(self.planner(LiveBatteryPlanner).observe(frame).strategy,
                         Strategy.CAPACITY)

    def test_unknown_ev_blocks_peak_support_in_both_planners(self):
        frame = replace(FRAME, ev=EvState.UNKNOWN, ev_peak_correction_w=500)
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                plan = self.planner(kind).observe(frame)
                self.assertEqual(plan.strategy, Strategy.WAIT_EV)
                self.assertIn('ev_intervention_first', plan.blocked)
                self.assertFalse(any(t.discharge_w for t in plan.targets))

    def test_exhausted_ev_intervention_allows_unavoidable_peak_support(self):
        frame = replace(FRAME, capacity_risk=Risk.UNAVOIDABLE, ev_intervention_exhausted=True)
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                plan = self.planner(kind).observe(frame)
                self.assertEqual(plan.strategy, Strategy.CAPACITY)
                self.assertEqual(plan.targets[0].discharge_w, 800)

    def test_solar_charge_ceiling_is_explicit_in_each_planner(self):
        unit = replace(UNIT, soc=20, capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(-2200, NOW),
                        ev=EvState.IDLE, solar_w=3000, capacity_risk=Risk.WITHIN_TARGET)
        policy = BatteryPolicy(unit_caps={'battery': UnitCaps(charge_w=2500)})
        simulation = self.planner(SimulationBatteryPlanner, policy=policy).observe(frame)
        live = self.planner(LiveBatteryPlanner, policy=policy).observe(frame)
        self.assertEqual(simulation.strategy, Strategy.SOLAR)
        self.assertEqual(live.strategy, Strategy.SOLAR)
        self.assertEqual(simulation.targets[0].charge_w, 800)
        self.assertEqual(live.targets[0].charge_w, 2100)
        self.assertEqual(live.proposals, ())

    def test_observed_charge_power_has_different_policy_ceilings(self):
        unit = replace(UNIT, soc=20, ac=Reading(-1000, NOW), capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(-1500, NOW),
                        ev=EvState.IDLE, solar_w=3000, capacity_risk=Risk.WITHIN_TARGET)
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual(simulation.strategy, Strategy.DEGRADED)
        self.assertIn('observed_ac_limit_exceeded', simulation.blocked)
        self.assertEqual(live.strategy, Strategy.SOLAR)

    def test_live_prefers_reported_discharge_cap_and_publishes_that_order(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89, max_discharge_w=100)
        frame = replace(FRAME, batteries=(first, second), ev=EvState.IDLE)
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual([t.key for t in simulation.targets], ['first', 'second'])
        self.assertEqual([t.discharge_w for t in simulation.targets], [500, 0])
        self.assertEqual([t.key for t in live.targets], ['second', 'first'])
        self.assertEqual([t.discharge_w for t in live.targets], [500, 0])

    def test_simulation_retains_hypothetical_allocation_history(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89)
        frame = replace(FRAME, batteries=(first, second), ev=EvState.IDLE)
        planner = self.planner(SimulationBatteryPlanner)
        planner.observe(frame)
        next_frame = fresh(replace(frame, batteries=(replace(first, soc=88), replace(second, soc=90))),
                           NOW + timedelta(seconds=5))
        plan = planner.observe(next_frame)
        self.assertEqual([t.discharge_w for t in plan.targets], [500, 0])

    def test_only_simulation_generates_hypothetical_setting_proposals(self):
        unit = replace(UNIT, discharge_cutoff=10, capabilities=replace(
            UNIT.capabilities, self_limits=True, zero_discharge=True, zero_charge=True,
            manufacturer_floor=10, native_soc_limits=True,
            discharge_soc=NativeRange(10, 100, 1)))
        frame = replace(FRAME, batteries=(unit,), ev=EvState.IDLE)
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertTrue(simulation.proposals)
        self.assertEqual(live.proposals, ())

    def test_ordinary_demand_needs_new_reports_and_twenty_second_hold(self):
        frame = replace(FRAME, ev=EvState.IDLE, capacity_risk=Risk.WITHIN_TARGET,
                        grid=Reading(800, NOW))
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind)
                self.assertEqual(planner.observe(frame).strategy, Strategy.PRESERVE)
                duplicate = replace(frame, now=NOW + timedelta(seconds=20))
                self.assertEqual(planner.observe(duplicate).strategy, Strategy.PRESERVE)
                self.assertEqual(planner.observe(fresh(frame, duplicate.now)).strategy,
                                 Strategy.SELF_CONSUMPTION)

    def test_backward_clock_reset_preserves_concrete_policy_and_reserve_preference(self):
        frame = replace(FRAME, ev_peak_correction_w=500)
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind)
                planner.winter_preservation = False
                planner.observe(fresh(frame, NOW + timedelta(seconds=40)))
                expected = self.planner(kind)
                expected.winter_preservation = False
                self.assertEqual(planner.observe(frame), expected.observe(frame))
                self.assertFalse(planner.winter_preservation)


if __name__ == '__main__':
    unittest.main()
