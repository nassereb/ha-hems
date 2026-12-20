"""Operator control tests using the real manager, live pipeline, and native executor."""

import support  # noqa: F401
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, UNIT
from hems.models.battery import BatteryPlan, DischargeCommand, FleetSnapshot, Setting, Strategy, Target, WorkMode
from hems.models.readings import Reading
from hems.models.state import LiveControlResult
from hems.planning.capacity import Risk
from hems.control.live import LiveControlPipeline

with home_assistant_boundaries():
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from hems.control.executor import NativeExecutor
    from hems.control.manager import BatteryControlManager


class BatteryControlManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = patch('hems.control.executor.dt_util.utcnow', return_value=NOW)
        self.utcnow = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.entry = SimpleNamespace(options={})
        self.fleet = (UNIT,)
        self.state = SimpleNamespace(fleet=self.fleet, live=LiveControlResult())
        self.frame = FleetSnapshot(now=NOW, batteries=self.fleet, grid=Reading(1000, NOW))
        self.telemetry = SimpleNamespace(names={'battery': 'Battery'})
        self.top_up = SimpleNamespace(enabled=False, engaged=False, owned_battery_key=None, status='Off')
        self.top_up.enable = Mock(side_effect=lambda **kwargs: setattr(self.top_up, 'enabled', True))
        self.top_up.disable = Mock(side_effect=lambda: setattr(self.top_up, 'enabled', False))
        self.refresh = Mock()
        self.update = Mock(side_effect=lambda entry, *, options: setattr(entry, 'options', options))
        self.hass = SimpleNamespace(is_stopping=False,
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
        self.native = self.make_executor()
        self.live = LiveControlPipeline(local_tz=NOW.tzinfo, options=lambda: self.entry.options)
        self.manager = BatteryControlManager(
            self.hass, self.entry, telemetry=self.telemetry, native=self.native,
            top_up=self.top_up,
            refresh=self.refresh, state=lambda: self.state,
        )

    def add_unit(self, key):
        self.telemetry.names[key] = key
        self.fleet += (replace(UNIT, key=key),)
        self.frame = replace(self.frame, batteries=self.fleet)
        self.state.fleet = self.fleet

    def make_executor(self, started=NOW - timedelta(seconds=10)):
        with patch("hems.control.executor.dt_util.utcnow", return_value=started):
            return NativeExecutor(self.hass, self.adapter, lambda now: self.frame,
                                  lambda frame: self.live.candidate(frame, self.native, self.top_up),
                                  Mock())

    def restart(self, started=NOW - timedelta(seconds=10)):
        self.native = self.make_executor(started)
        self.top_up.enabled = False
        self.manager = BatteryControlManager(
            self.hass, self.entry, telemetry=self.telemetry, native=self.native,
            top_up=self.top_up,
            refresh=self.refresh, state=lambda: self.state,
        )

    def test_on_preferences_resume_after_restart_without_writing_at_construction(self):
        self.manager.start_automatic()
        self.manager.set_top_up(True)
        self.top_up.enable.reset_mock()
        self.restart()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertTrue(self.manager.top_up_enabled)
        self.assertFalse(self.native.active)
        self.adapter.write_discharge.assert_not_called()
        self.top_up.enable.assert_not_called()
        self.manager.resume_saved_controls()
        self.assertTrue(self.native.active)
        self.assertTrue(self.top_up.enabled)
        self.manager.resume_saved_controls()
        self.top_up.enable.assert_called_once_with()

    def test_off_preferences_stay_off_after_restart(self):
        self.manager.start_automatic()
        self.manager.set_top_up(True)
        self.manager.stop_automatic()
        self.restart()
        self.manager.resume_saved_controls()
        self.assertFalse(self.manager.automatic_enabled)
        self.assertFalse(self.manager.top_up_enabled)

    def test_enabled_management_retries_missing_readings_and_runtime_disarm(self):
        self.manager.start_automatic()
        self.restart()
        self.frame = replace(self.frame, batteries=(replace(UNIT, soc=None),))
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertFalse(self.native.active)
        self.frame = replace(self.frame, batteries=(UNIT,))
        self.manager.resume_saved_controls()
        self.assertTrue(self.native.active)
        self.native.disarm('battery')
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertTrue(self.native.active)
        self.assertTrue(self.entry.options['automatic_management'])

    def test_stop_cancels_pending_resume(self):
        self.manager.start_automatic()
        self.manager.set_top_up(True)
        self.restart()
        self.top_up.enable.reset_mock()
        self.manager.stop_automatic()
        self.manager.resume_saved_controls()
        self.assertFalse(self.manager.automatic_enabled)
        self.assertFalse(self.manager.top_up_enabled)
        self.top_up.enable.assert_not_called()

    def test_top_up_resume_waits_for_readiness(self):
        self.manager.set_top_up(True)
        self.restart()
        self.top_up.enable.side_effect = HomeAssistantError('Waiting for RS485 readings')
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.top_up_enabled)
        self.assertFalse(self.top_up.enabled)
        self.assertIn('RS485 readings', self.top_up.status)
        self.top_up.enable.side_effect = lambda **kwargs: setattr(self.top_up, 'enabled', True)
        self.manager.resume_saved_controls()
        self.assertTrue(self.top_up.enabled)

    def test_construction_never_restores_authority(self):
        self.assertFalse(self.native.active)
        self.assertEqual(self.native.armed, set())
        self.assertEqual(self.manager.battery_control_status,
                         'Monitoring only \u00b7 automatic management is off')
        self.adapter.write_discharge.assert_not_called()
        self.refresh.assert_not_called()

    def test_automatic_management_controls_ready_batteries_without_approvals(self):
        self.manager.start_automatic()
        self.assertEqual(self.native.armed, {'battery'})
        self.assertTrue(self.native.active)
        self.manager.start_automatic()
        self.assertEqual(self.native.armed, {'battery'})
        self.adapter.write_discharge.assert_not_called()

    def test_unavailable_readbacks_block_start(self):
        self.frame = replace(self.frame, batteries=(replace(UNIT, soc=None),))
        with self.assertRaisesRegex(HomeAssistantError, 'Fresh SOC'):
            self.manager.start_automatic()
        self.assertFalse(self.native.active)
        self.adapter.write_discharge.assert_not_called()

    def test_automatic_start_never_takes_over_manual_or_trade_mode(self):
        for mode in (WorkMode.MANUAL, WorkMode.TRADE):
            with self.subTest(mode=mode):
                self.frame = replace(self.frame, batteries=(replace(UNIT, mode=mode),))
                with self.assertRaisesRegex(HomeAssistantError, 'Self Consumption'):
                    self.manager.start_automatic()
                self.assertEqual(self.native.armed, set())
        self.adapter.write_discharge.assert_not_called()

    def test_failure_on_one_unit_does_not_disarm_another_ready_unit(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.manager.start_automatic()
        self.assertEqual(set(self.native.armed), {'battery'})

    def test_external_setting_change_keeps_automatic_management_armed(self):
        self.manager.start_automatic()
        change = SimpleNamespace(battery='battery', setting=Setting.DISCHARGE_W, current=500)
        self.assertFalse(self.native.observed_change(change, Context(user_id='operator')))
        self.assertTrue(self.native.active)
        self.assertEqual(self.manager.unit_status('battery'), 'Managed by HEMS')

    def test_edited_peak_cap_loses_ownership_before_the_next_command(self):
        self.manager.start_automatic()
        self.report(NOW, 300)
        self.native.owned_capacity.add("battery")
        self.native.last_confirmed_w["battery"] = 500
        self.frame = replace(self.frame, capacity_risk=Risk.WITHIN_TARGET, peak_correction_w=800)
        self.native.schedule = Mock()
        result = self.live.observe(self.frame, self.native, self.top_up)
        self.assertEqual(result.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(self.manager.battery_strategy_state, 'waiting')
        self.state.live = result
        self.assertEqual(self.manager.battery_strategy_state, 'capacity')
        self.assertEqual(self.native.owned_capacity, set())
        self.native.schedule.assert_called_once_with(
            self.frame, DischargeCommand("battery", 0, peak=True),
        )

    def test_missing_readings_show_waiting_and_resume_automatically(self):
        self.manager.start_automatic()
        self.state.fleet = (replace(UNIT, soc=None),)
        self.assertEqual(self.manager.unit_status("battery"), "Managed by HEMS \u00b7 waiting for readings")
        self.state.fleet = (UNIT,)
        self.assertEqual(self.manager.unit_status("battery"), "Managed by HEMS")
        self.assertTrue(self.native.active)

    def test_enabled_management_retries_other_batteries_when_one_is_already_armed(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.manager.start_automatic()
        self.assertEqual(set(self.native.armed), {'battery'})
        self.frame = replace(self.frame, batteries=self.fleet)
        self.manager.resume_saved_controls()
        self.assertEqual(set(self.native.armed), {'battery', 'other'})

    def report(self, now, cap, *, grid=300, charge_w=0):
        self.utcnow.return_value = now
        battery = replace(UNIT, max_discharge_w=cap, max_charge_w=charge_w, ac=Reading(0, now))
        self.frame = replace(self.frame, now=now, grid=Reading(grid, now), batteries=(battery,))
        self.state.fleet = self.frame.batteries

    async def run_write(self, now):
        ticks = iter((now, now, now + timedelta(seconds=1)))
        settled = now + timedelta(seconds=6)
        with patch("hems.control.executor.dt_util.utcnow", side_effect=lambda: next(ticks, settled)):
            self.live.observe(self.frame, self.native, self.top_up)
            await self.native._task

    async def test_unconfirmed_write_recovers_from_the_device_cap(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                self.restart()
                self.report(NOW, 0)
                self.manager.start_automatic()

                def lose_connection(*args):
                    self.frame = replace(self.frame, batteries=(replace(UNIT, ac=None),))
                self.adapter.write_discharge = AsyncMock(side_effect=lose_connection)
                with self.assertLogs("hems.control.executor", level="WARNING"):
                    await self.run_write(NOW)
                self.assertTrue(self.native.active)
                self.assertTrue(self.manager.automatic_enabled)
                self.assertTrue(self.native.busy)
                self.assertFalse(self.native.last_confirmed_w)

                self.report(NOW + timedelta(seconds=20), 0)
                self.live.observe(self.frame, self.native, self.top_up)
                self.assertIsNone(self.native._task)
                self.adapter.write_discharge.assert_awaited_once()

                now = NOW + timedelta(seconds=45)
                self.report(now, 500 if applied else 300)
                if applied:
                    self.live.observe(self.frame, self.native, self.top_up)
                    self.assertIsNone(self.native._task)
                    self.adapter.write_discharge.assert_awaited_once()
                else:
                    self.adapter.write_discharge = AsyncMock(side_effect=lambda *args: self.report(
                        now + timedelta(seconds=6), 500
                    ))
                    await self.run_write(now)
                    self.adapter.write_discharge.assert_awaited_once_with("battery", 500, "number.battery", ANY)
                    self.assertEqual(self.native.last_confirmed_w["battery"], 500)

    async def test_automatic_management_uses_new_reports_after_restart(self):
        self.manager.start_automatic()
        self.report(NOW, 0)
        self.restart(started=NOW)
        self.adapter.write_discharge = AsyncMock()
        self.utcnow.return_value = NOW + timedelta(seconds=5)
        self.manager.resume_saved_controls()
        self.live.observe(replace(self.frame, now=self.utcnow.return_value), self.native, self.top_up)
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
                self.manager.start_automatic()
                self.report(NOW, 0)
                self.adapter.write_discharge = AsyncMock()
                self.live.observe(self.frame, self.native, self.top_up)
                self.report(NOW, cap, grid=grid)
                await self.native._task
                self.adapter.write_discharge.assert_not_awaited()
                self.assertTrue(self.native.active)

    async def test_charge_setting_edit_keeps_confirmed_discharge_cap(self):
        self.manager.start_automatic()
        self.report(NOW, 0)
        self.adapter.write_discharge = AsyncMock(side_effect=lambda *args: self.report(
            NOW + timedelta(seconds=6), 500, charge_w=250
        ))
        await self.run_write(NOW)
        self.assertEqual(self.native.last_confirmed_w["battery"], 500)
        self.assertTrue(self.native.active)

    def test_stop_hems_disarms_all_batteries_and_releases_top_up(self):
        self.add_unit('other')
        self.manager.start_automatic()
        self.manager.stop_automatic()
        self.assertEqual(self.native.armed, set())
        self.top_up.disable.assert_called_once_with()
        self.adapter.write_discharge.assert_not_called()

    def test_automatic_switch_off_leaves_separate_top_up_enabled(self):
        self.manager.start_automatic()
        self.manager.stop_automatic(include_top_up=False)
        self.assertEqual(self.native.armed, set())
        self.top_up.disable.assert_not_called()

    def test_strategy_reports_live_decisions_and_clears_when_disarmed(self):
        self.assertEqual(self.manager.battery_strategy_state, 'inactive')
        self.manager.start_automatic()
        self.assertEqual(self.manager.battery_strategy_state, 'waiting')
        for strategy in (Strategy.PRESERVE, Strategy.SOLAR, Strategy.SELF_CONSUMPTION,
                         Strategy.CAPACITY, Strategy.DEGRADED):
            self.state.live = LiveControlResult(armed=True, plan=BatteryPlan(strategy))
            self.assertEqual(self.manager.battery_strategy_state, strategy.value)
        self.manager.stop_automatic()
        # A previous plan must never appear as an active decision after Stop.
        self.assertEqual(self.manager.battery_strategy_state, 'inactive')

    def test_top_up_ownership_takes_priority_over_discharge_strategy(self):
        self.manager.start_automatic()
        self.state.live = LiveControlResult(armed=True, plan=BatteryPlan(Strategy.SELF_CONSUMPTION))
        self.top_up.engaged = True
        self.top_up.enabled = True
        self.top_up.status = 'Starting top-up'
        self.assertEqual(self.manager.battery_strategy_state, 'waiting')
        self.top_up.status = 'Charging'
        self.assertEqual(self.manager.battery_strategy_state, 'top_up')
        self.assertEqual(self.manager.battery_control_status, 'Charging')
        self.top_up.status = 'Releasing RS485 control'
        self.assertEqual(self.manager.battery_strategy_state, 'releasing_top_up')
        self.top_up.engaged = False
        self.assertEqual(self.manager.battery_strategy_state, Strategy.SELF_CONSUMPTION.value)

    def test_capacity_status_keeps_other_batteries_available_during_recovery(self):
        self.manager.start_automatic()
        self.top_up.engaged = True
        self.top_up.status = 'Could not confirm charging stopped; retrying in 30s'
        self.assertEqual(self.manager.capacity_status,
                         'Available on other eligible batteries while top-up releases its battery')
        self.state.live = LiveControlResult(armed=True, plan=BatteryPlan(
            Strategy.CAPACITY, targets=(Target('other', 10, discharge_w=800),),
        ))
        self.assertEqual(self.manager.battery_strategy_state, 'capacity')
        self.assertEqual(self.manager.battery_control_status,
                         'Peak protection \u00b7 no battery support confirmed')
        self.top_up.engaged = False
        self.assertEqual(self.manager.capacity_status, 'Available to help limit quarter-hour import')

    def test_preference_update_refreshes_immediately_after_saving(self):
        self.refresh.side_effect = lambda: self.assertFalse(self.entry.options['capacity_protection'])
        self.manager.set_discharge_preference('capacity_protection', False)
        self.update.assert_called_once()
        self.refresh.assert_called_once_with()
        self.assertEqual(self.manager.capacity_status, 'Off \u00b7 quarter-hour monitoring continues')

    def test_retired_winter_preference_cannot_disable_fixed_reserve(self):
        self.manager.start_automatic()
        self.update.reset_mock()
        with self.assertRaisesRegex(ValueError, 'Unknown battery preference'):
            self.manager.set_discharge_preference('winter_preservation', False)
        with self.assertRaisesRegex(ValueError, 'Unknown battery preference'):
            self.manager.set_discharge_preference('unknown', True)
        self.update.assert_not_called()
        self.refresh.assert_not_called()

    def test_live_status_distinguishes_planned_confirmed_and_measured_peak_support(self):
        self.manager.start_automatic()
        self.state.live = LiveControlResult(armed=True, plan=BatteryPlan(
            Strategy.CAPACITY, targets=(Target('battery', 10, discharge_w=500),),
        ))
        self.assertEqual(self.manager.battery_control_status,
                         'Peak protection \u00b7 no battery support confirmed')
        self.native.owned_capacity.add('battery')
        self.state.fleet = (replace(UNIT, max_discharge_w=500),)
        self.assertEqual(self.manager.battery_control_status,
                         'Peak support cap confirmed \u00b7 no discharge measured')
        self.state.fleet = (replace(self.state.fleet[0], ac=Reading(400, NOW)),)
        self.assertEqual(self.manager.battery_control_status,
                         'Batteries are helping limit quarter-hour import')
        self.assertEqual(self.manager.battery_strategy_state, Strategy.CAPACITY.value)
        self.manager.stop_automatic()
        self.assertEqual(self.manager.battery_strategy_state, "inactive")


if __name__ == '__main__':
    unittest.main()
