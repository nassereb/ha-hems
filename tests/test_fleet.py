"""Operator control tests using the real fleet, live pipeline, and native executor."""

import support  # noqa: F401
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, UNIT, DischargeHarness, DischargeScenario
from hems.models.battery import (
    BatteryPlan, DischargeCommand, DischargeGoal, DischargeLimits, FleetSnapshot, Setting, Strategy, Target, WorkMode,
)
from hems.diagnostics import battery_strategy, unit_status
from hems.models.readings import Reading
from hems.settings import discharge_limits
from hems.planning.capacity import Risk

with home_assistant_boundaries():
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from hems.control.fleet import FleetBMS
    from hems.coordinator import HemsCoordinator


class BatteryFleetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = patch('hems.control.executor.dt_util.utcnow', return_value=NOW)
        self.utcnow = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.entry = SimpleNamespace(data={}, options={})
        self.fleet = (UNIT,)
        self.frame = DischargeScenario(now=NOW, batteries=self.fleet, grid=Reading(1000, NOW))
        self.telemetry = SimpleNamespace(
            names={'battery': 'Battery'}, batteries=lambda now: self.frame.batteries,
        )
        self.top_up = SimpleNamespace(enabled=False, engaged=False, owned_battery_key=None, status='Off')
        self.top_up.configure = Mock()
        self.top_up.enable = Mock(side_effect=lambda **kwargs: setattr(self.top_up, 'enabled', True))
        self.top_up.disable = Mock(side_effect=lambda: setattr(self.top_up, 'enabled', False))
        self.refresh = Mock()
        self.update = Mock(side_effect=lambda entry, *, options: setattr(entry, 'options', options))
        self.hass = SimpleNamespace(is_stopping=False,
                                    config=SimpleNamespace(time_zone='UTC'),
                                    async_create_background_task=lambda coroutine, name: asyncio.create_task(coroutine),
                                    config_entries=SimpleNamespace(async_update_entry=self.update))
        self.adapter = Mock()
        self.adapter.discharge_entity.side_effect = lambda key: 'number.' + key
        self.adapter.read_battery.side_effect = lambda key, now: next(
            (battery for battery in self.frame.batteries if battery.key == key), None,
        )
        self.adapter.read_discharge.side_effect = lambda key, now: (
            Reading(self.frame.batteries[0].max_discharge_w, self.frame.batteries[0].ac.reported_at)
            if self.frame.batteries[0].ac is not None else None
        )
        self.controller = self.make_fleet()
        with (
            patch("hems.coordinator.FleetBMS", return_value=self.controller),
            patch("hems.coordinator.ZoneInfo", return_value=NOW.tzinfo),
        ):
            self.coordinator = HemsCoordinator(self.hass, self.entry)
        self.coordinator._refresh_control = self.refresh

    def add_unit(self, key):
        self.telemetry.names[key] = key
        self.fleet += (replace(UNIT, key=key),)
        self.frame = replace(self.frame, batteries=self.fleet)
        self.controller._batteries = self.fleet

    def make_fleet(self, started=NOW - timedelta(seconds=10)):
        with (
            patch("hems.control.executor.dt_util.utcnow", return_value=started),
            patch("hems.control.fleet.MarstekTelemetry", return_value=self.telemetry),
            patch("hems.control.fleet.MarstekServiceAdapter", return_value=self.adapter),
            patch("hems.control.fleet.TopUpController", return_value=self.top_up),
        ):
            controller = FleetBMS(
                self.hass, tuple(self.telemetry.names),
                recheck_discharge=lambda now, power: (
                    replace(self.frame, now=now).request(power, self.entry.options),
                    discharge_limits(self.entry.options),
                ),
                changed=Mock(),
            )
        controller._batteries = self.fleet
        self.native = controller._native
        self.live = DischargeHarness(local_tz=NOW.tzinfo, options=lambda: self.entry.options)
        return controller

    def restart(self, started=NOW - timedelta(seconds=10)):
        self.top_up.enabled = False
        self.controller = self.make_fleet(started)
        self.coordinator.fleet = self.controller

    def restore_controls(self):
        self.controller.restore_controls(
            discharge=self.coordinator.automatic_enabled, top_up=self.coordinator.top_up_enabled,
        )

    def test_on_preferences_resume_after_restart_without_writing_at_construction(self):
        self.coordinator.start_automatic()
        self.coordinator.enable_top_up()
        self.top_up.enable.reset_mock()
        self.restart()
        self.assertTrue(self.coordinator.automatic_enabled)
        self.assertTrue(self.coordinator.top_up_enabled)
        self.assertFalse(self.controller.discharge_active)
        self.adapter.write_discharge.assert_not_called()
        self.top_up.enable.assert_not_called()
        self.restore_controls()
        self.assertTrue(self.controller.discharge_active)
        self.assertTrue(self.top_up.enabled)
        self.restore_controls()
        self.top_up.enable.assert_called_once_with()

    def test_off_preferences_stay_off_after_restart(self):
        self.coordinator.start_automatic()
        self.coordinator.enable_top_up()
        self.coordinator.stop_hems()
        self.restart()
        self.restore_controls()
        self.assertFalse(self.coordinator.automatic_enabled)
        self.assertFalse(self.coordinator.top_up_enabled)

    def test_enabled_management_retries_missing_readings_and_runtime_disarm(self):
        self.coordinator.start_automatic()
        self.restart()
        self.frame = replace(self.frame, batteries=(replace(UNIT, soc=None),))
        self.restore_controls()
        self.assertTrue(self.coordinator.automatic_enabled)
        self.assertFalse(self.controller.discharge_active)
        self.frame = replace(self.frame, batteries=(UNIT,))
        self.restore_controls()
        self.assertTrue(self.controller.discharge_active)
        self.controller._armed.remove('battery')
        self.restore_controls()
        self.assertTrue(self.coordinator.automatic_enabled)
        self.assertTrue(self.controller.discharge_active)
        self.assertTrue(self.entry.options['automatic_management'])

    def test_stop_cancels_pending_resume(self):
        self.coordinator.start_automatic()
        self.coordinator.enable_top_up()
        self.restart()
        self.top_up.enable.reset_mock()
        self.coordinator.stop_hems()
        self.restore_controls()
        self.assertFalse(self.coordinator.automatic_enabled)
        self.assertFalse(self.coordinator.top_up_enabled)
        self.top_up.enable.assert_not_called()

    def test_top_up_resume_waits_for_readiness(self):
        self.coordinator.enable_top_up()
        self.restart()
        self.top_up.enable.side_effect = HomeAssistantError('Waiting for RS485 readings')
        self.restore_controls()
        self.assertTrue(self.coordinator.top_up_enabled)
        self.assertFalse(self.top_up.enabled)
        self.assertIn('RS485 readings', self.top_up.status)
        self.top_up.enable.side_effect = lambda **kwargs: setattr(self.top_up, 'enabled', True)
        self.restore_controls()
        self.assertTrue(self.top_up.enabled)

    def test_construction_never_restores_authority(self):
        self.assertFalse(self.controller.discharge_active)
        self.assertEqual(self.controller._armed, set())
        self.assertEqual(self.coordinator.battery_control_status,
                         'Monitoring only \u00b7 automatic management is off')
        self.adapter.write_discharge.assert_not_called()
        self.refresh.assert_not_called()

    def test_automatic_management_controls_ready_batteries_without_approvals(self):
        self.coordinator.start_automatic()
        self.assertEqual(self.controller._armed, {'battery'})
        self.assertTrue(self.controller.discharge_active)
        self.coordinator.start_automatic()
        self.assertEqual(self.controller._armed, {'battery'})
        self.adapter.write_discharge.assert_not_called()

    def test_unavailable_readbacks_block_start(self):
        self.frame = replace(self.frame, batteries=(replace(UNIT, soc=None),))
        with self.assertRaisesRegex(HomeAssistantError, 'Fresh SOC'):
            self.coordinator.start_automatic()
        self.assertFalse(self.controller.discharge_active)
        self.adapter.write_discharge.assert_not_called()

    def test_automatic_start_never_takes_over_manual_or_trade_mode(self):
        for mode in (WorkMode.MANUAL, WorkMode.TRADE):
            with self.subTest(mode=mode):
                self.frame = replace(self.frame, batteries=(replace(UNIT, mode=mode),))
                with self.assertRaisesRegex(HomeAssistantError, 'Self Consumption'):
                    self.coordinator.start_automatic()
                self.assertEqual(self.controller._armed, set())
        self.adapter.write_discharge.assert_not_called()

    def test_failure_on_one_unit_does_not_disarm_another_ready_unit(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.coordinator.start_automatic()
        self.assertEqual(set(self.controller._armed), {'battery'})

    def test_allocates_a_watt_goal_with_only_battery_readbacks(self):
        self.add_unit('other')
        self.coordinator.start_automatic()
        snapshot = FleetSnapshot(now=NOW, batteries=self.fleet)
        goal = DischargeGoal(
            watts=1200, increase_budget_w=1200, reserve=20, ordinary_reserve=20,
            strategy=Strategy.SELF_CONSUMPTION,
        )
        self.native.schedule = Mock()
        result = self.controller.apply_discharge(snapshot, goal, DischargeLimits())
        self.assertEqual([target.discharge_w for target in result.plan.targets], [800, 400])
        self.native.schedule.assert_called_once_with(NOW, DischargeCommand('battery', 800), 0)

    def test_external_setting_change_keeps_automatic_management_armed(self):
        self.coordinator.start_automatic()
        change = SimpleNamespace(battery='battery', setting=Setting.DISCHARGE_W, current=500)
        self.assertFalse(self.native.observed_change(change, Context(user_id='operator')))
        self.assertTrue(self.controller.discharge_active)
        self.assertEqual(unit_status(self.controller.status(), 'battery'), 'Managed by HEMS')

    def test_edited_peak_cap_loses_ownership_before_the_next_command(self):
        self.coordinator.start_automatic()
        self.report(NOW, 300)
        self.controller._owned_support.add("battery")
        self.controller._last_confirmed_w["battery"] = 500
        self.frame = replace(self.frame, capacity_risk=Risk.WITHIN_TARGET, peak_correction_w=800)
        self.native.schedule = Mock()
        self.assertEqual(battery_strategy(self.controller.status()), 'waiting')
        result = self.live.observe(self.frame, self.controller, self.top_up)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(battery_strategy(self.controller.status()), 'capacity')
        self.assertEqual(self.controller._owned_support, set())
        self.native.schedule.assert_called_once_with(
            self.frame.now, DischargeCommand("battery", 0, peak=True), 300,
        )

    def test_missing_readings_show_waiting_and_resume_automatically(self):
        self.coordinator.start_automatic()
        self.controller._batteries = (replace(UNIT, soc=None),)
        self.assertEqual(unit_status(self.controller.status(), "battery"), "Managed by HEMS \u00b7 waiting for readings")
        self.controller._batteries = (UNIT,)
        self.assertEqual(unit_status(self.controller.status(), "battery"), "Managed by HEMS")
        self.assertTrue(self.controller.discharge_active)

    def test_enabled_management_retries_other_batteries_when_one_is_already_armed(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.coordinator.start_automatic()
        self.assertEqual(set(self.controller._armed), {'battery'})
        self.frame = replace(self.frame, batteries=self.fleet)
        self.restore_controls()
        self.assertEqual(set(self.controller._armed), {'battery', 'other'})

    def report(self, now, cap, *, grid=300, charge_w=0):
        self.utcnow.return_value = now
        battery = replace(UNIT, max_discharge_w=cap, max_charge_w=charge_w, ac=Reading(0, now))
        self.frame = replace(
            self.frame, now=now, grid=Reading(grid, now), counter=Reading(1000, now), batteries=(battery,),
        )
        self.controller._batteries = self.frame.batteries

    async def run_write(self, now):
        ticks = iter((now, now, now + timedelta(seconds=1)))
        settled = now + timedelta(seconds=6)
        with patch("hems.control.executor.dt_util.utcnow", side_effect=lambda: next(ticks, settled)):
            self.live.observe(self.frame, self.controller, self.top_up)
            await self.native._task

    async def test_unconfirmed_write_recovers_from_the_device_cap(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                self.restart()
                self.report(NOW, 0)
                self.coordinator.start_automatic()

                def lose_connection(*args):
                    self.frame = replace(self.frame, batteries=(replace(UNIT, ac=None),))
                self.adapter.write_discharge = AsyncMock(side_effect=lose_connection)
                with self.assertLogs("hems.control.executor", level="WARNING"):
                    await self.run_write(NOW)
                self.assertTrue(self.controller.discharge_active)
                self.assertTrue(self.coordinator.automatic_enabled)
                self.assertTrue(self.native.busy)
                self.assertFalse(self.controller._last_confirmed_w)

                self.report(NOW + timedelta(seconds=20), 0)
                self.live.observe(self.frame, self.controller, self.top_up)
                self.assertIsNone(self.native._task)
                self.adapter.write_discharge.assert_awaited_once()

                now = NOW + timedelta(seconds=45)
                self.report(now, 500 if applied else 300)
                if applied:
                    self.live.observe(self.frame, self.controller, self.top_up)
                    self.assertIsNone(self.native._task)
                    self.adapter.write_discharge.assert_awaited_once()
                else:
                    self.adapter.write_discharge = AsyncMock(side_effect=lambda *args: self.report(
                        now + timedelta(seconds=6), 500
                    ))
                    await self.run_write(now)
                    self.adapter.write_discharge.assert_awaited_once_with("battery", 500, "number.battery", ANY)
                    self.assertEqual(self.controller._last_confirmed_w["battery"], 500)

    async def test_automatic_management_uses_new_reports_after_restart(self):
        self.coordinator.start_automatic()
        self.report(NOW, 0)
        self.restart(started=NOW)
        self.adapter.write_discharge = AsyncMock()
        self.utcnow.return_value = NOW + timedelta(seconds=5)
        self.restore_controls()
        self.live.observe(replace(self.frame, now=self.utcnow.return_value), self.controller, self.top_up)
        await self.native._task
        self.adapter.write_discharge.assert_not_awaited()

        now = NOW + timedelta(seconds=6)
        self.report(now, 350)
        self.adapter.write_discharge.side_effect = lambda *args: self.report(now + timedelta(seconds=6), 500)
        await self.run_write(now)
        self.adapter.write_discharge.assert_awaited_once_with("battery", 500, "number.battery", ANY)

    async def test_changed_demand_or_battery_cap_discards_a_queued_command(self):
        for cap, grid in ((0, 0), (300, 300)):
            with self.subTest(cap=cap, grid=grid):
                self.coordinator.start_automatic()
                self.report(NOW, 0)
                self.adapter.write_discharge = AsyncMock()
                self.live.observe(self.frame, self.controller, self.top_up)
                self.report(NOW, cap, grid=grid)
                await self.native._task
                self.adapter.write_discharge.assert_not_awaited()
                self.assertTrue(self.controller.discharge_active)

    async def test_stricter_configured_limit_discards_a_queued_command(self):
        self.coordinator.start_automatic()
        self.report(NOW, 0)
        self.adapter.write_discharge = AsyncMock()
        self.live.observe(self.frame, self.controller, self.top_up)
        self.assertEqual(self.native.discharge_request, DischargeCommand('battery', 500))

        self.entry.options = {**self.entry.options, 'fleet_max_discharge_w': 200}
        await self.native._task
        self.adapter.write_discharge.assert_not_awaited()

    async def test_charge_setting_edit_keeps_confirmed_discharge_cap(self):
        self.coordinator.start_automatic()
        self.report(NOW, 0)
        self.adapter.write_discharge = AsyncMock(side_effect=lambda *args: self.report(
            NOW + timedelta(seconds=6), 500, charge_w=250
        ))
        await self.run_write(NOW)
        self.assertEqual(self.controller._last_confirmed_w["battery"], 500)
        self.assertTrue(self.controller.discharge_active)

    def test_stop_hems_disarms_all_batteries_and_releases_top_up(self):
        self.add_unit('other')
        self.coordinator.start_automatic()
        self.coordinator.stop_hems()
        self.assertEqual(self.controller._armed, set())
        self.top_up.disable.assert_called_once_with()
        self.adapter.write_discharge.assert_not_called()

    def test_automatic_switch_off_leaves_separate_top_up_enabled(self):
        self.coordinator.start_automatic()
        self.coordinator.stop_automatic()
        self.assertEqual(self.controller._armed, set())
        self.top_up.disable.assert_not_called()

    def test_strategy_reports_live_decisions_and_clears_when_disarmed(self):
        self.assertEqual(battery_strategy(self.controller.status()), 'inactive')
        self.coordinator.start_automatic()
        self.assertEqual(battery_strategy(self.controller.status()), 'waiting')
        for strategy in (Strategy.PRESERVE, Strategy.SOLAR, Strategy.SELF_CONSUMPTION,
                         Strategy.CAPACITY, Strategy.DEGRADED):
            self.controller._plan = BatteryPlan(strategy)
            self.assertEqual(battery_strategy(self.controller.status()), strategy.value)
        self.coordinator.stop_hems()
        # A previous plan must never appear as an active decision after Stop.
        self.assertEqual(battery_strategy(self.controller.status()), 'inactive')

    def test_top_up_ownership_takes_priority_over_discharge_strategy(self):
        self.coordinator.start_automatic()
        self.controller._plan = BatteryPlan(Strategy.SELF_CONSUMPTION)
        self.top_up.engaged = True
        self.top_up.enabled = True
        self.top_up.status = 'Starting top-up'
        self.assertEqual(battery_strategy(self.controller.status()), 'waiting')
        self.top_up.status = 'Charging'
        self.assertEqual(battery_strategy(self.controller.status()), 'top_up')
        self.assertEqual(self.coordinator.battery_control_status, 'Charging')
        self.top_up.status = 'Releasing RS485 control'
        self.assertEqual(battery_strategy(self.controller.status()), 'releasing_top_up')
        self.top_up.engaged = False
        self.assertEqual(battery_strategy(self.controller.status()), Strategy.SELF_CONSUMPTION.value)

    def test_capacity_status_keeps_other_batteries_available_during_recovery(self):
        self.coordinator.start_automatic()
        self.top_up.engaged = True
        self.top_up.status = 'Could not confirm charging stopped; retrying in 30s'
        self.assertEqual(self.coordinator.capacity_status,
                         'Available on other eligible batteries while top-up releases its battery')
        self.controller._plan = BatteryPlan(
            Strategy.CAPACITY, targets=(Target('other', 10, discharge_w=800),),
        )
        self.assertEqual(battery_strategy(self.controller.status()), 'capacity')
        self.assertEqual(self.coordinator.battery_control_status,
                         'Peak protection \u00b7 no battery support confirmed')
        self.top_up.engaged = False
        self.assertEqual(self.coordinator.capacity_status, 'Available to help limit quarter-hour import')

    def test_preference_update_refreshes_immediately_after_saving(self):
        self.refresh.side_effect = lambda: self.assertFalse(self.entry.options['capacity_protection'])
        self.coordinator.set_discharge_preference('capacity_protection', False)
        self.update.assert_called_once()
        self.refresh.assert_called_once_with()
        self.assertEqual(self.coordinator.capacity_status, 'Off \u00b7 quarter-hour monitoring continues')

    def test_retired_winter_preference_cannot_disable_fixed_reserve(self):
        self.coordinator.start_automatic()
        self.update.reset_mock()
        with self.assertRaisesRegex(ValueError, 'Unknown battery preference'):
            self.coordinator.set_discharge_preference('winter_preservation', False)
        with self.assertRaisesRegex(ValueError, 'Unknown battery preference'):
            self.coordinator.set_discharge_preference('unknown', True)
        self.update.assert_not_called()
        self.refresh.assert_not_called()

    def test_live_status_distinguishes_planned_confirmed_and_measured_peak_support(self):
        self.coordinator.start_automatic()
        self.controller._plan = BatteryPlan(
            Strategy.CAPACITY, targets=(Target('battery', 10, discharge_w=500),),
        )
        self.assertEqual(self.coordinator.battery_control_status,
                         'Peak protection \u00b7 no battery support confirmed')
        self.controller._owned_support.add('battery')
        self.controller._batteries = (replace(UNIT, max_discharge_w=500),)
        self.assertEqual(self.coordinator.battery_control_status,
                         'Peak support cap confirmed \u00b7 no discharge measured')
        self.controller._batteries = (replace(self.controller._batteries[0], ac=Reading(400, NOW)),)
        self.assertEqual(self.coordinator.battery_control_status,
                         'Batteries are helping limit quarter-hour import')
        self.assertEqual(battery_strategy(self.controller.status()), Strategy.CAPACITY.value)
        self.coordinator.stop_hems()
        self.assertEqual(battery_strategy(self.controller.status()), "inactive")


if __name__ == '__main__':
    unittest.main()
