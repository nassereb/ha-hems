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

    def test_small_household_load_is_supplied_immediately(self):
        for demand in (1, 100, 250, 400, 500):
            with self.subTest(demand=demand):
                frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                                grid=Reading(demand, NOW))
                plan = self.planner(LiveBatteryPlanner).observe(frame)
                self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)
                self.assertEqual(plan.targets[0].discharge_w, demand + 200)
                self.assertEqual(plan.reserve, 20)

    def test_ordinary_discharge_moves_from_25_percent_to_higher_charge_battery(self):
        low = replace(UNIT, key='low', soc=25, max_discharge_w=800,
                      ac=Reading(800, NOW))
        high = replace(UNIT, key='high', soc=49)
        other = replace(UNIT, key='other', soc=48)
        frame = replace(FRAME, batteries=(low, high, other),
                        grid=Reading(0, NOW), capacity_risk=Risk.WITHIN_TARGET)
        planner = self.planner(LiveBatteryPlanner)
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

    def test_no_headroom_without_positive_net_demand(self):
        planner = self.planner(LiveBatteryPlanner)
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(600, NOW))
        for seconds in (0, 10, 20):
            planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
        for seconds, demand in ((30, 0), (40, -100)):
            frame = replace(frame, grid=Reading(demand, NOW))
            plan = planner.observe(fresh(frame, NOW + timedelta(seconds=seconds)))
            self.assertEqual(plan.strategy, Strategy.PRESERVE)
            self.assertTrue(all(t.discharge_w == 0 for t in plan.targets))

    def test_fixed_reserve_applies_all_day_and_peak_can_use_it(self):
        for hour in (0, 6, 12, 16, 19, 21, 23):
            for soc in (10, 15, 20, 23, 50):
                with self.subTest(hour=hour, soc=soc):
                    now = NOW.replace(hour=hour)
                    frame = fresh(replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                                          grid=Reading(250, NOW),
                                          batteries=(replace(UNIT, soc=soc),)), now)
                    planner = self.planner(LiveBatteryPlanner)
                    ordinary = planner.observe(frame)
                    self.assertEqual(ordinary.reserve, 20)
                    self.assertEqual(ordinary.targets[0].discharge_w, 450 if soc >= 23 else 0)
                    peak = planner.observe(replace(frame, capacity_risk=Risk.AT_RISK))
                    self.assertEqual(peak.targets[0].discharge_w, 250 if soc > 10 else 0)

    def test_reserve_settings_are_validated_and_old_policy_is_ignored(self):
        options = update_number({}, 'peak_soc_reserve', 30)
        plan = self.planner(LiveBatteryPlanner, policy=BatteryPolicy.from_options(options)).observe(
            replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(250, NOW)))
        self.assertEqual(plan.reserve, 30)
        legacy = BatteryPolicy.from_options({'winter_profile': {'invalid': True},
                                            'winter_preservation': False,
                                            'discharge_threshold_w': 3000,
                                            'discharge_hysteresis_w': 1000})
        self.assertEqual(legacy, BatteryPolicy())
        self.assertEqual(BatteryPolicy.from_options({'emergency_soc_reserve': 35}).peak_soc_reserve, 35)
        for invalid in (9, 101, 20.5, True, float('nan'), float('inf')):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                update_number({}, 'peak_soc_reserve', invalid)
        with self.assertRaisesRegex(ValueError, 'cannot exceed'):
            update_number({}, 'emergency_soc_reserve', 30)
        with self.assertRaisesRegex(ValueError, 'cannot exceed'):
            update_number({'emergency_soc_reserve': 15}, 'peak_soc_reserve', 10)

    def test_backward_clock_reset_preserves_concrete_policy(self):
        frame = FRAME
        for kind in PLANNERS:
            with self.subTest(planner=kind.__name__):
                planner = self.planner(kind, policy=BatteryPolicy(peak_soc_reserve=30))
                planner.observe(fresh(frame, NOW + timedelta(seconds=40)))
                expected = self.planner(kind, policy=BatteryPolicy(peak_soc_reserve=30))
                self.assertEqual(planner.observe(frame), expected.observe(frame))


if __name__ == '__main__':
    unittest.main()
