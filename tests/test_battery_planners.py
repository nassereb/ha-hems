"""Regression coverage for live battery policy."""

import support  # noqa: F401
from dataclasses import replace
from datetime import timedelta
import unittest

from test_pipelines import NOW, UNIT, FRAME
from hems.models.battery import NativeRange, SiteLimits, Strategy
from hems.models.readings import Reading
from hems.planning.capacity import Risk
from hems.planning.live_battery import LiveBatteryPlanner
from hems.settings import BatteryPolicy, UnitCaps, update_number
from hems.control.permissions import Control
from hems.control.safety import live_stage
from hems.models.battery import Proposal, Setting
from test_pipelines import PROOF, ARMED


PLANNERS = (LiveBatteryPlanner,)
SITE = SiteLimits(discharge_w=2400, charge_w=7500, shared_p1=True)


def fresh(frame, now):
    return replace(frame, now=now, grid=Reading(frame.grid.value, now), batteries=tuple(
        replace(unit, ac=Reading(unit.ac.value, now)) for unit in frame.batteries
    ))


class BatteryPlannerTests(unittest.TestCase):
    def planner(self, kind, **kwargs):
        return kind(local_tz=NOW.tzinfo, site=SITE, **kwargs)

    def test_live_planner_support_peak_without_appliance_status(self):
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                plan = self.planner(kind).observe(FRAME)
                self.assertEqual(plan.strategy, Strategy.CAPACITY)
                self.assertEqual(plan.targets[0].discharge_w, 500)

    def test_unavoidable_peak_uses_available_battery_support(self):
        frame = replace(FRAME, capacity_risk=Risk.UNAVOIDABLE)
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                plan = self.planner(kind).observe(frame)
                self.assertEqual(plan.strategy, Strategy.CAPACITY)
                self.assertEqual(plan.targets[0].discharge_w, 800)

    def test_solar_charge_ceiling_is_explicit_in_each_planner(self):
        unit = replace(UNIT, soc=20, capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(-2200, NOW),
                        solar_w=3000, capacity_risk=Risk.WITHIN_TARGET)
        policy = BatteryPolicy(unit_caps={'battery': UnitCaps(charge_w=2500)})
        live = self.planner(LiveBatteryPlanner, policy=policy).observe(frame)
        self.assertEqual(live.strategy, Strategy.SOLAR)
        self.assertEqual(live.targets[0].charge_w, 2100)
        self.assertEqual(live.proposals, ())

    def test_observed_charge_power_uses_live_ceiling(self):
        unit = replace(UNIT, soc=20, ac=Reading(-1000, NOW), capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(-1500, NOW),
                        solar_w=3000, capacity_risk=Risk.WITHIN_TARGET)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual(live.strategy, Strategy.SOLAR)

    def test_live_prefers_reported_discharge_cap_and_publishes_that_order(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89, max_discharge_w=100)
        frame = replace(FRAME, batteries=(first, second))
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual([t.key for t in live.targets], ['second', 'first'])
        self.assertEqual([t.discharge_w for t in live.targets], [500, 0])

    def test_ordinary_demand_needs_new_reports_and_twenty_second_hold(self):
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        grid=Reading(800, NOW))
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind)
                self.assertEqual(planner.observe(frame).strategy, Strategy.PRESERVE)
                duplicate = replace(frame, now=NOW + timedelta(seconds=20))
                self.assertEqual(planner.observe(duplicate).strategy, Strategy.PRESERVE)
                self.assertEqual(planner.observe(fresh(frame, duplicate.now)).strategy,
                                 Strategy.SELF_CONSUMPTION)

    def test_ordinary_discharge_moves_from_25_percent_to_higher_charge_battery(self):
        low = replace(UNIT, key='low', soc=25, max_discharge_w=800,
                      ac=Reading(800, NOW))
        high = replace(UNIT, key='high', soc=49)
        other = replace(UNIT, key='other', soc=48)
        frame = replace(FRAME, batteries=(low, high, other),
                        grid=Reading(0, NOW), capacity_risk=Risk.WITHIN_TARGET)
        planner = self.planner(LiveBatteryPlanner)
        planner.winter_preservation = False
        for seconds in (0, 10, 20):
            frame = fresh(frame, NOW + timedelta(seconds=seconds))
            plan = planner.observe(frame)
        self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual({t.key: t.discharge_w for t in plan.targets},
                         {'low': 0, 'high': 800, 'other': 200})
        permissions = {b.key: PROOF for b in frame.batteries}
        armed = {b.key: ARMED['battery'] for b in frame.batteries}
        self.assertEqual(
            live_stage(frame, plan.targets, permissions, armed, {}, set(),
                       ordinary_reserve=20),
            (Proposal('low', Setting.DISCHARGE_W, 0), Control.DISCHARGE))
        # Only permit the replacement after the old cap and measured flow clear.
        frame = replace(frame, grid=Reading(800, frame.now), batteries=(
            replace(frame.batteries[0], max_discharge_w=0,
                    ac=Reading(0, frame.now)), *frame.batteries[1:]))
        self.assertEqual(
            live_stage(frame, plan.targets, permissions, armed, {}, set(),
                       ordinary_reserve=20),
            (Proposal('high', Setting.DISCHARGE_W, 800), Control.DISCHARGE))

    def ordinary_plan(self, demand, *, site=SITE, policy=BatteryPolicy(), batteries=None):
        planner = LiveBatteryPlanner(local_tz=NOW.tzinfo, site=site, policy=policy)
        planner.winter_preservation = False
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        grid=Reading(demand, NOW), batteries=batteries or (
                            replace(UNIT, key='low', soc=25),
                            replace(UNIT, key='high', soc=49),
                            replace(UNIT, key='middle', soc=45)))
        for seconds in (0, 10, 20):
            plan = planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
        self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)
        return {t.key: t.discharge_w for t in plan.targets}

    def test_self_consumption_adds_200_watts_once_across_the_fleet(self):
        for demand, expected in (
            (600, (800, 0, 0)), (800, (800, 200, 0)),
            (801, (800, 201, 0)), (1000, (800, 400, 0)),
            (1200, (800, 600, 0)), (1600, (800, 800, 200)),
            (1601, (800, 800, 201)), (1900, (800, 800, 500)),
            (3000, (800, 800, 800)),
        ):
            with self.subTest(demand=demand):
                targets = self.ordinary_plan(demand)
                self.assertEqual(tuple(targets[key] for key in ('high', 'middle', 'low')), expected)

    def test_native_self_consumption_preserves_combined_site_limit(self):
        targets = self.ordinary_plan(1200, site=replace(SITE, discharge_w=1300))
        self.assertEqual(targets, {'high': 800, 'middle': 500, 'low': 0})

    def test_native_self_consumption_uses_configured_and_native_unit_limits(self):
        policy = BatteryPolicy(unit_caps={'high': UnitCaps(discharge_w=600)})
        targets = self.ordinary_plan(700, policy=policy)
        self.assertEqual(targets, {'high': 600, 'middle': 300, 'low': 0})
        batteries = (replace(UNIT, key='high', soc=49, capabilities=replace(
            UNIT.capabilities, discharge_w=NativeRange(0, 650, 50))),
            replace(UNIT, key='middle', soc=45))
        self.assertEqual(self.ordinary_plan(700, batteries=batteries),
                         {'high': 650, 'middle': 250})

    def test_native_self_consumption_respects_reserves_and_unarmed_units(self):
        batteries = (replace(UNIT, key='highest', soc=90),
                     replace(UNIT, key='eligible', soc=49),
                     replace(UNIT, key='empty', soc=10, capabilities=replace(
                         UNIT.capabilities, manufacturer_floor=10)))
        policy = BatteryPolicy(unit_caps={'highest': UnitCaps(discharge_w=0)})
        self.assertEqual(self.ordinary_plan(1200, batteries=batteries, policy=policy),
                         {'highest': 0, 'eligible': 800, 'empty': 0})

    def test_native_self_consumption_keeps_one_battery_without_parallel_permission(self):
        targets = self.ordinary_plan(1200, site=replace(SITE, shared_p1=False))
        self.assertEqual(targets, {'high': 800, 'middle': 0, 'low': 0})

    def test_no_headroom_without_positive_net_demand_during_stop_hold(self):
        planner = self.planner(LiveBatteryPlanner)
        planner.winter_preservation = False
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(600, NOW))
        for seconds in (0, 10, 20):
            planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
        for seconds, demand in ((30, 0), (40, -100)):
            frame = replace(frame, grid=Reading(demand, NOW))
            plan = planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
            self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)
            self.assertTrue(all(t.discharge_w == 0 for t in plan.targets))

    def test_ordinary_discharge_stops_after_low_demand_hold(self):
        high = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(2778, NOW))
        low = replace(high, grid=Reading(400, NOW))
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind)
                for seconds in (0, 10, 20):
                    planner.observe(fresh(high, NOW + timedelta(seconds=seconds)))
                for seconds in (25, 35):
                    self.assertEqual(planner.observe(fresh(low, NOW + timedelta(seconds=seconds))).strategy,
                                     Strategy.SELF_CONSUMPTION)
                self.assertEqual(planner.observe(fresh(low, NOW + timedelta(seconds=45))).strategy,
                                 Strategy.PRESERVE)

    def test_saved_threshold_changes_live_planner(self):
        options = update_number({}, 'discharge_threshold_w', 1000)
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind, policy=BatteryPolicy.from_options(options))
                frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(800, NOW))
                for seconds in (0, 10, 20):
                    plan = planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
                self.assertEqual(plan.strategy, Strategy.PRESERVE)
                frame = replace(frame, grid=Reading(1050, NOW))
                for seconds in (25, 35, 45):
                    plan = planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
                self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)

        for invalid in (99, 3001, 500.5, True, float('nan'), float('inf')):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                update_number({}, 'discharge_threshold_w', invalid)

    def test_backward_clock_reset_preserves_concrete_policy_and_reserve_preference(self):
        frame = FRAME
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
