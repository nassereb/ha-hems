"""Regression coverage for live battery policy."""

import support  # noqa: F401
from dataclasses import replace
from datetime import timedelta
import unittest

from test_pipelines import NOW, UNIT, FRAME
from hems.models.battery import NativeRange, Strategy
from hems.models.readings import Reading
from hems.planning.capacity import Risk
from hems.planning.live_battery import PEAK_RISK, plan_discharge
from hems.settings import BatteryPolicy, DischargeLimits, update_number
from hems.control.safety import live_stage
from hems.models.battery import Proposal, Setting


def fresh(frame, now):
    return replace(frame, now=now, grid=Reading(frame.grid.value, now), batteries=tuple(
        replace(unit, ac=Reading(unit.ac.value, now)) for unit in frame.batteries
    ))


class BatteryPlannerTests(unittest.TestCase):
    def plan(self, frame, *, limits=DischargeLimits(), policy=BatteryPolicy(), managed=None):
        keys = {b.key for b in frame.batteries} if managed is None else managed
        return plan_discharge(frame, keys, limits, policy, peak=frame.capacity_risk in PEAK_RISK)

    def test_unavoidable_peak_uses_available_battery_support(self):
        plan = self.plan(replace(FRAME, capacity_risk=Risk.UNAVOIDABLE))
        self.assertEqual(plan.strategy, Strategy.CAPACITY)
        self.assertEqual(plan.targets[0].discharge_w, 800)

    def test_native_solar_charging_at_2500_w_does_not_degrade_discharge_plan(self):
        unit = replace(UNIT, soc=20, ac=Reading(-2500, NOW), capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(-1500, NOW),
                        capacity_risk=Risk.WITHIN_TARGET)
        live = self.plan(frame)
        self.assertEqual(live.strategy, Strategy.SOLAR)

    def test_live_prefers_reported_discharge_cap_and_publishes_that_order(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89, max_discharge_w=100)
        frame = replace(FRAME, batteries=(first, second))
        live = self.plan(frame)
        self.assertEqual([t.key for t in live.targets], ['second', 'first'])
        self.assertEqual([t.discharge_w for t in live.targets], [500, 0])

    def test_small_household_load_is_supplied_immediately(self):
        for demand in (1, 100, 250, 400, 500):
            with self.subTest(demand=demand):
                frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                                grid=Reading(demand, NOW))
                plan = self.plan(frame)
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
        for seconds in (0, 10, 20):
            frame = fresh(frame, NOW + timedelta(seconds=seconds))
            plan = self.plan(frame)
        self.assertEqual(plan.strategy, Strategy.SELF_CONSUMPTION)
        self.assertEqual({t.key: t.discharge_w for t in plan.targets},
                         {'low': 0, 'high': 800, 'other': 200})
        armed = {b.key for b in frame.batteries}
        self.assertEqual(
            live_stage(frame, plan.targets, DischargeLimits(), armed, set(),
                       reserve=20, peak=False),
            Proposal('low', Setting.DISCHARGE_W, 0))
        # Only permit the replacement after the old cap and measured flow clear.
        frame = replace(frame, grid=Reading(800, frame.now), batteries=(
            replace(frame.batteries[0], max_discharge_w=0,
                    ac=Reading(0, frame.now)), *frame.batteries[1:]))
        self.assertEqual(
            live_stage(frame, plan.targets, DischargeLimits(), armed, set(),
                       reserve=20, peak=False),
            Proposal('high', Setting.DISCHARGE_W, 800))

    def ordinary_plan(self, demand, *, limits=DischargeLimits(), batteries=None, managed=None):
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                        grid=Reading(demand, NOW), batteries=batteries or (
                            replace(UNIT, key='low', soc=25),
                            replace(UNIT, key='high', soc=49),
                            replace(UNIT, key='middle', soc=45)))
        for seconds in (0, 10, 20):
            plan = self.plan(fresh(frame, NOW + timedelta(seconds=seconds)), limits=limits, managed=managed)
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
        targets = self.ordinary_plan(1200, limits=DischargeLimits(site_w=1300))
        self.assertEqual(targets, {'high': 800, 'middle': 500, 'low': 0})

    def test_native_self_consumption_uses_configured_and_native_unit_limits(self):
        limits = DischargeLimits(unit_w={'high': 600})
        targets = self.ordinary_plan(700, limits=limits)
        self.assertEqual(targets, {'high': 600, 'middle': 300, 'low': 0})
        batteries = (replace(UNIT, key='high', soc=49, capabilities=replace(
            UNIT.capabilities, discharge_w=NativeRange(0, 650, 50))),
            replace(UNIT, key='middle', soc=45))
        self.assertEqual(self.ordinary_plan(700, batteries=batteries),
                         {'high': 650, 'middle': 250})

    def test_native_self_consumption_respects_reserves_and_unarmed_units(self):
        batteries = (replace(UNIT, key='highest', soc=90),
                     replace(UNIT, key='eligible', soc=49),
                     replace(UNIT, key='empty', soc=10))
        self.assertEqual(self.ordinary_plan(1200, batteries=batteries, managed={'eligible', 'empty'}),
                         {'highest': 0, 'eligible': 800, 'empty': 0})

    def test_no_headroom_without_positive_net_demand(self):
        frame = replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(600, NOW))
        for seconds in (0, 10, 20):
            self.plan(fresh(frame, NOW + timedelta(seconds=seconds)))
        for seconds, demand in ((30, 0), (40, -100)):
            frame = replace(frame, grid=Reading(demand, NOW))
            plan = self.plan(fresh(frame, NOW + timedelta(seconds=seconds)))
            self.assertIn(plan.strategy, {Strategy.PRESERVE, Strategy.SOLAR})
            self.assertTrue(all(t.discharge_w == 0 for t in plan.targets))

    def test_fixed_reserve_applies_all_day_and_peak_can_use_it(self):
        for hour in (0, 6, 12, 16, 19, 21, 23):
            for soc in (10, 15, 20, 23, 50):
                with self.subTest(hour=hour, soc=soc):
                    now = NOW.replace(hour=hour)
                    frame = fresh(replace(FRAME, capacity_risk=Risk.WITHIN_TARGET,
                                          grid=Reading(250, NOW),
                                          batteries=(replace(UNIT, soc=soc),)), now)
                    ordinary = self.plan(frame)
                    self.assertEqual(ordinary.reserve, 20)
                    self.assertEqual(ordinary.targets[0].discharge_w, 450 if soc >= 23 else 0)
                    peak = self.plan(replace(frame, capacity_risk=Risk.AT_RISK))
                    self.assertEqual(peak.targets[0].discharge_w, 250 if soc > 10 else 0)

    def test_reserve_settings_are_validated_and_old_policy_is_ignored(self):
        options = update_number({}, 'peak_soc_reserve', 30)
        plan = self.plan(replace(FRAME, capacity_risk=Risk.WITHIN_TARGET, grid=Reading(250, NOW)),
                         policy=BatteryPolicy.from_options(options))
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

if __name__ == '__main__':
    unittest.main()
