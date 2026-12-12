"""Regression coverage for the distinct simulation and live battery policies."""

import support  # noqa: F401
from dataclasses import replace
from datetime import timedelta
import unittest

from test_pipelines import NOW, UNIT, FRAME
from hems.models.battery import GridMethod, NativeRange, Proposal, Setting, SiteLimits, Strategy
from hems.models.readings import Reading
from hems.planning.capacity import Risk
from hems.planning.simulation_battery import SimulationBatteryPlanner
from hems.planning.live_battery import LiveBatteryPlanner
from hems.settings import BatteryPolicy, UnitCaps, update_number


PLANNERS = (SimulationBatteryPlanner, LiveBatteryPlanner)
SITE = SiteLimits(discharge_w=2400, charge_w=7500, shared_p1=True)


def fresh(frame, now):
    return replace(frame, now=now, grid=Reading(frame.grid.value, now), batteries=tuple(
        replace(unit, ac=Reading(unit.ac.value, now)) for unit in frame.batteries
    ))


class BatteryPlannerTests(unittest.TestCase):
    def planner(self, kind, **kwargs):
        return kind(local_tz=NOW.tzinfo, site=SITE, **kwargs)

    def test_both_planners_support_peak_without_appliance_status(self):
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
                        solar_w=3000, capacity_risk=Risk.WITHIN_TARGET)
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual(simulation.strategy, Strategy.DEGRADED)
        self.assertIn('observed_ac_limit_exceeded', simulation.blocked)
        self.assertEqual(live.strategy, Strategy.SOLAR)

    def test_live_prefers_reported_discharge_cap_and_publishes_that_order(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89, max_discharge_w=100)
        frame = replace(FRAME, batteries=(first, second))
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertEqual([t.key for t in simulation.targets], ['first', 'second'])
        self.assertEqual([t.discharge_w for t in simulation.targets], [500, 0])
        self.assertEqual([t.key for t in live.targets], ['second', 'first'])
        self.assertEqual([t.discharge_w for t in live.targets], [500, 0])

    def test_simulation_retains_hypothetical_allocation_history(self):
        first = replace(UNIT, key='first', soc=90)
        second = replace(UNIT, key='second', soc=89)
        frame = replace(FRAME, batteries=(first, second))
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
        frame = replace(FRAME, batteries=(unit,))
        simulation = self.planner(SimulationBatteryPlanner).observe(frame)
        live = self.planner(LiveBatteryPlanner).observe(frame)
        self.assertTrue(simulation.proposals)
        self.assertEqual(live.proposals, ())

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

    def test_saved_threshold_changes_both_planners(self):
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

    def test_bounded_grid_charge_uses_headroom_and_expiry_without_ev_interlock(self):
        unit = replace(UNIT, soc=50, charge_cutoff=80, discharge_cutoff=70, capabilities=replace(
            UNIT.capabilities, bounded_grid=GridMethod.MANUAL, self_limits=True,
            limits_across_modes=True, zero_discharge=True, zero_charge=True,
            manufacturer_floor=10, native_soc_limits=True,
            charge_soc=NativeRange(10, 100, 1), discharge_soc=NativeRange(10, 100, 1)))
        frame = replace(FRAME, batteries=(unit,), grid=Reading(500, NOW),
                        capacity_risk=Risk.WITHIN_TARGET, allowed_import_w=2000,
                        off_peak_until=NOW + timedelta(minutes=30))
        plan = self.planner(SimulationBatteryPlanner).observe(frame)
        self.assertEqual(plan.strategy, Strategy.GRID_CHARGE)
        lease = plan.targets[0].grid
        self.assertIsNotNone(lease)
        self.assertEqual(lease.watts, 800)
        self.assertEqual(lease.expires_at, NOW + timedelta(minutes=5))
        self.assertEqual(plan.proposals, (Proposal('battery', Setting.START_GRID, lease),))

        # A missing tariff contract, exhausted headroom or missing native expiry still blocks starts.
        for invalid in (replace(frame, off_peak_until=None),
                        replace(frame, allowed_import_w=550),
                        replace(frame, batteries=(replace(unit, capabilities=replace(
                            unit.capabilities, bounded_grid=None)),))):
            with self.subTest(frame=invalid):
                blocked = self.planner(SimulationBatteryPlanner).observe(invalid)
                self.assertFalse(any(t.grid for t in blocked.targets))
                self.assertFalse(any(p.setting is Setting.START_GRID for p in blocked.proposals))

        expired = replace(lease, expires_at=NOW)
        invalid = replace(frame, batteries=(replace(unit, grid_lease=expired, max_charge_w=800),))
        self.assertEqual(self.planner(SimulationBatteryPlanner).observe(invalid).proposals,
                         (Proposal('battery', Setting.STOP_GRID, None),))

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
