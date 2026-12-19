"""Operator control tests using the real manager, live pipeline, and native executor."""

import support  # noqa: F401
from dataclasses import asdict, replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, UNIT, PROOF
from hems.models.battery import BatteryPlan, FleetSnapshot, NativeRange, Proposal, Setting, Strategy, Target, WorkMode
from hems.models.readings import Reading
from hems.control.live import LiveControlPipeline
from hems.control.permissions import Control, NATIVE_PERMITS, Permission

with home_assistant_boundaries():
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from hems.control.executor import NativeExecutor, Pending
    from hems.control.manager import BatteryControlManager


class BatteryControlManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = patch('hems.control.manager.dt_util.utcnow', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.entry = SimpleNamespace(options={})
        self.permissions = {'battery': PROOF}
        self.fleet = (UNIT,)
        self.state = SimpleNamespace(fleet=self.fleet)
        self.frame = FleetSnapshot(now=NOW, batteries=self.fleet, grid=Reading(1000, NOW))
        self.telemetry = SimpleNamespace(batteries=Mock(side_effect=lambda now: self.fleet))
        self.top_up = SimpleNamespace(enabled=False, engaged=False, status='Off')
        self.top_up.enable = Mock(side_effect=lambda **kwargs: setattr(self.top_up, 'enabled', True))
        self.top_up.disable = Mock(side_effect=lambda: setattr(self.top_up, 'enabled', False))
        self.refresh = Mock()
        self.update = Mock(side_effect=lambda entry, *, options: setattr(entry, 'options', options))
        self.hass = SimpleNamespace(is_stopping=False,
                                    config_entries=SimpleNamespace(async_update_entry=self.update))
        self.adapter = Mock()
        self.adapter.target.side_effect = lambda proposal: 'number.' + proposal.battery
        self.adapter.read.return_value = Reading(0, NOW)
        self.native = NativeExecutor(self.hass, 'test', self.adapter, lambda now: self.frame,
                                     lambda frame: None, Mock(),
                                     automatic_management=lambda: self.entry.options.get('automatic_management', False))
        self.live = LiveControlPipeline(local_tz=NOW.tzinfo,
                                        options=lambda: self.entry.options,
                                        permissions=self.permissions)
        self.manager = BatteryControlManager(
            self.hass, self.entry, telemetry=self.telemetry, native=self.native,
            live=self.live, top_up=self.top_up, permissions=self.permissions,
            refresh=self.refresh, state=lambda: self.state,
        )

    def add_unit(self, key, proof=PROOF):
        self.permissions[key] = proof
        self.fleet += (replace(UNIT, key=key),)
        self.frame = replace(self.frame, batteries=self.fleet)
        self.state.fleet = self.fleet

    def restart(self):
        self.native = NativeExecutor(self.hass, 'test', self.adapter, lambda now: self.frame,
                                     lambda frame: None, Mock(),
                                     automatic_management=lambda: self.entry.options.get('automatic_management', False))
        self.top_up.enabled = False
        self.manager = BatteryControlManager(
            self.hass, self.entry, telemetry=self.telemetry, native=self.native,
            live=self.live, top_up=self.top_up, permissions=self.permissions,
            refresh=self.refresh, state=lambda: self.state,
        )

    def test_on_preferences_resume_after_restart_without_writing_at_construction(self):
        self.manager.start_automatic()
        self.manager.set_top_up(True)
        self.restart()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertTrue(self.manager.top_up_enabled)
        self.assertFalse(self.manager.discharge_managed)
        self.adapter.write.assert_not_called()
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.discharge_managed)
        self.assertTrue(self.top_up.enabled)
        self.top_up.enable.assert_called_with(restoring=True)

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
        self.assertFalse(self.manager.discharge_managed)
        self.frame = replace(self.frame, batteries=(UNIT,))
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.discharge_managed)
        self.manager.disarm('battery')
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertTrue(self.manager.discharge_managed)
        self.assertTrue(self.entry.options['automatic_management'])

    def test_stop_cancels_pending_resume(self):
        self.manager.start_automatic()
        self.manager.set_top_up(True)
        self.restart()
        self.manager.stop_automatic()
        self.manager.resume_saved_controls()
        self.assertFalse(self.manager.automatic_enabled)
        self.assertFalse(self.manager.top_up_enabled)

    async def test_saved_on_does_not_bypass_uncertain_command(self):
        self.manager.start_automatic()
        self.restart()
        self.native._store.value = {'battery': 'battery', 'setting': Setting.DISCHARGE_W}
        await self.native.async_load()
        self.manager.resume_saved_controls()
        self.assertTrue(self.manager.automatic_enabled)
        self.assertFalse(self.manager.discharge_managed)
        self.adapter.write.assert_not_called()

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
        self.assertFalse(self.manager.discharge_managed)
        self.assertEqual(self.manager.armed, {})
        self.assertEqual(self.manager.battery_control_status,
                         'Monitoring only \u00b7 automatic management is off')
        self.adapter.write.assert_not_called()
        self.refresh.assert_not_called()

    async def test_restart_with_uncertain_command_requires_reconciliation(self):
        self.native._store.value = {'battery': 'battery', 'setting': Setting.DISCHARGE_W}
        await self.native.async_load()
        self.assertEqual(self.manager.armed, {})
        self.assertEqual(self.manager.battery_control_status,
                         'Check battery settings before restarting HEMS')
        with self.assertRaisesRegex(HomeAssistantError, 'uncertain native command'):
            self.manager.start_automatic()
        self.adapter.write.assert_not_called()

    def test_automatic_management_arms_only_approved_scopes_and_is_idempotent(self):
        self.manager.start_automatic()
        self.assertEqual(self.manager.armed['battery'], {Control.DISCHARGE, Control.CAPACITY})
        self.assertTrue(self.manager.discharge_managed)
        self.manager.start_automatic()
        self.assertEqual(self.manager.armed['battery'], {Control.DISCHARGE, Control.CAPACITY})
        self.adapter.write.assert_not_called()

    def test_missing_approval_and_unavailable_readbacks_block_start(self):
        self.permissions['battery'] = Permission()
        with self.assertRaisesRegex(HomeAssistantError, 'No battery is approved'):
            self.manager.start_automatic()
        self.permissions['battery'] = PROOF
        self.frame = replace(self.frame, batteries=(replace(UNIT, soc=None),))
        with self.assertRaisesRegex(HomeAssistantError, 'Fresh native'):
            self.manager.start_automatic()
        self.assertFalse(self.manager.discharge_managed)
        self.adapter.write.assert_not_called()

    def test_automatic_start_never_takes_over_manual_or_trade_mode(self):
        for mode in (WorkMode.MANUAL, WorkMode.TRADE):
            with self.subTest(mode=mode):
                self.frame = replace(self.frame, batteries=(replace(UNIT, mode=mode),))
                with self.assertRaisesRegex(HomeAssistantError, 'Self Consumption'):
                    self.manager.start_automatic()
                self.assertEqual(self.manager.armed, {})
        self.adapter.write.assert_not_called()

    def test_failure_on_one_unit_does_not_disarm_another_ready_unit(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.manager.start_automatic()
        self.assertEqual(set(self.manager.armed), {'battery'})

    def test_unverified_concurrent_authority_is_rejected(self):
        self.add_unit('other', replace(PROOF, owner_ordinary_cap=False, electrical=True,
                                      safe_stop_and_loss=True, floor_pct=10,
                                      self_discharge=True, zero_discharge=True))
        self.manager.arm_native('battery', Control.DISCHARGE)
        with self.assertRaisesRegex(HomeAssistantError, 'verified shared P1'):
            self.manager.arm_native('other', Control.DISCHARGE)
        self.assertEqual(set(self.manager.armed), {'battery'})

    def test_owner_cap_rotation_and_verified_shared_p1_are_allowed(self):
        self.add_unit('other')
        self.manager.start_automatic()
        self.assertEqual(set(self.manager.armed), {'battery', 'other'})
        self.manager.stop_automatic()
        shared = replace(PROOF, owner_ordinary_cap=False, electrical=True,
                         safe_stop_and_loss=True, floor_pct=10, self_discharge=True,
                         zero_discharge=True, shared_p1=True, capacity_verified=True)
        self.permissions.update(battery=shared, other=shared)
        self.manager.start_automatic()
        self.assertEqual(set(self.manager.armed), {'battery', 'other'})

    def test_reserve_permission_requires_cutoff_covering_fixed_reserve(self):
        self.permissions['battery'] = replace(
            PROOF, owner_ordinary_cap=False, electrical=True, safe_stop_and_loss=True,
            floor_pct=10, native_discharge_soc=True,
        )
        self.fleet = (replace(UNIT, discharge_cutoff=10,
                              capabilities=replace(UNIT.capabilities,
                                                   discharge_soc=NativeRange(10, 15, 1))),)
        self.frame = replace(self.frame, batteries=self.fleet)
        with self.assertRaisesRegex(HomeAssistantError, 'cutoff cannot cover'):
            self.manager.arm_native('battery', Control.RESERVE)
        self.telemetry.batteries.assert_called_with(NOW)
        self.fleet = (replace(self.fleet[0], capabilities=replace(
            self.fleet[0].capabilities, discharge_soc=NativeRange(10, 80, 1))),)
        self.frame = replace(self.frame, batteries=self.fleet)
        self.manager.arm_native('battery', Control.RESERVE)
        self.assertEqual(self.manager.armed['battery'], {Control.RESERVE})
        self.assertFalse(self.manager.discharge_managed)

    def test_external_setting_change_keeps_automatic_management_armed(self):
        self.manager.start_automatic()
        change = SimpleNamespace(battery='battery', setting=Setting.DISCHARGE_W, current=500)
        self.assertFalse(self.native.observed_change(change, Context(user_id='operator')))
        self.assertTrue(self.manager.discharge_managed)
        self.assertEqual(self.manager.unit_status('battery'), 'Managed by HEMS')
        self.frame = replace(self.frame, batteries=(replace(UNIT, max_discharge_w=500),))
        candidate = Mock(return_value=None)
        self.native._candidate = candidate
        self.native.observe(self.frame)
        candidate.assert_called_once_with(self.frame)
        self.assertEqual(self.native._expected['battery'][1], 500)

    def test_advanced_control_still_yields_when_automatic_management_is_off(self):
        self.manager.arm_native('battery', Control.DISCHARGE)
        change = SimpleNamespace(battery='battery', setting=Setting.CHARGE_W, current=500)
        self.native.observed_change(change, Context(user_id='operator'))
        self.assertFalse(self.manager.discharge_managed)
        self.assertEqual(self.manager.unit_status('battery'), 'Manual override \u00b7 HEMS paused')

    def test_snapshot_setting_changes_keep_authority_without_an_event(self):
        self.manager.start_automatic()
        for setting in (dict(max_charge_w=500), dict(mode=WorkMode.MANUAL),
                        dict(max_discharge_w=500)):
            self.frame = replace(self.frame, batteries=(replace(UNIT, **setting),))
            self.native.observe(self.frame)
            self.assertTrue(self.manager.discharge_managed)
            self.assertEqual(self.native._expected['battery'],
                             tuple(getattr(self.frame.batteries[0], attr) for attr in
                                   ('max_charge_w', 'max_discharge_w', 'charge_cutoff',
                                    'discharge_cutoff', 'mode')))

    def test_temporary_reading_loss_keeps_authority_and_recovers(self):
        self.manager.start_automatic()
        self.native.observe(replace(self.frame, batteries=(replace(UNIT, soc=None),)))
        self.assertTrue(self.manager.discharge_managed)
        self.assertEqual(self.manager.unit_status('battery'), 'Managed by HEMS · waiting for readings')
        self.native.observe(self.frame)
        self.assertEqual(self.native.status['battery'], 'armed')

    def test_enabled_management_retries_other_batteries_when_one_is_already_armed(self):
        self.add_unit('other')
        self.frame = replace(self.frame, batteries=(UNIT, replace(UNIT, key='other', mode=WorkMode.MANUAL)))
        self.manager.start_automatic()
        self.assertEqual(set(self.manager.armed), {'battery'})
        self.frame = replace(self.frame, batteries=self.fleet)
        self.manager.resume_saved_controls()
        self.assertEqual(set(self.manager.armed), {'battery', 'other'})

    async def execute_change(self, *, charge_edit=False, discharge_edit=False, bad_readback=False,
                             stale_precheck=False):
        self.manager.start_automatic()
        proposal = Proposal('battery', Setting.DISCHARGE_W, 500)
        self.native._candidate = lambda frame: (proposal, Control.DISCHARGE)
        pending = Pending(proposal, Control.DISCHARGE, 0, self.native._expected['battery'],
                          'number.battery', NOW)
        clock = [NOW]
        def write(*args):
            clock[0] = NOW + timedelta(seconds=6)
            cap = 300 if discharge_edit or bad_readback else 500
            self.frame = replace(self.frame, batteries=(replace(
                UNIT, max_discharge_w=cap, max_charge_w=250 if charge_edit else 0,
                ac=Reading(0, clock[0])),))
            if charge_edit or discharge_edit:
                self.native.observed_change(SimpleNamespace(
                    battery='battery', setting=Setting.CHARGE_W if charge_edit else Setting.DISCHARGE_W,
                    current=250 if charge_edit else cap), Context(user_id='operator'))
        self.adapter.write = AsyncMock(side_effect=write)
        self.adapter.read.side_effect = lambda p, now: Reading(self.frame.batteries[0].max_discharge_w, clock[0])
        if stale_precheck:
            self.frame = replace(self.frame, batteries=(replace(UNIT, max_charge_w=250),))
        ticks = iter((NOW, NOW + timedelta(seconds=1), NOW + timedelta(seconds=6)))
        with patch('hems.control.executor.dt_util.utcnow',
                   side_effect=lambda: next(ticks, NOW + timedelta(seconds=6))):
            await self.native._execute(pending)

    async def test_external_charge_edit_during_write_replans_without_losing_authority(self):
        await self.execute_change(charge_edit=True)
        self.assertTrue(self.manager.discharge_managed)
        self.assertIsNone(self.native._journal)
        self.assertEqual(self.native.status['battery'], 'reconciling_settings')
        self.assertNotIn('battery', self.native.last_confirmed)

    async def test_external_discharge_edit_during_write_replans_without_losing_authority(self):
        await self.execute_change(discharge_edit=True)
        self.assertTrue(self.manager.discharge_managed)
        self.assertIsNone(self.native._journal)
        self.assertEqual(self.native.status['battery'], 'reconciling_settings')
        self.assertNotIn('battery', self.native.last_confirmed)

    async def test_stale_precheck_replans_without_writing_or_disarming(self):
        await self.execute_change(stale_precheck=True)
        self.adapter.write.assert_not_awaited()
        self.assertTrue(self.manager.discharge_managed)
        self.assertIsNone(self.native._journal)

    async def test_unexplained_readback_failure_still_requires_reconciliation(self):
        with self.assertLogs('hems.control.executor', level='WARNING'):
            await self.execute_change(bad_readback=True)
        self.assertFalse(self.manager.discharge_managed)
        self.assertTrue(self.manager.automatic_enabled)
        self.assertIsNotNone(self.native._journal)
        self.manager.resume_saved_controls()
        self.assertFalse(self.manager.discharge_managed)

    def test_stop_hems_disarms_all_scopes_and_releases_top_up(self):
        self.add_unit('other')
        self.manager.start_automatic()
        self.manager.stop_automatic()
        self.assertEqual(self.manager.armed, {})
        self.assertEqual(dict(self.manager.status), {'battery': 'user_stopped', 'other': 'user_stopped'})
        self.top_up.disable.assert_called_once_with()
        self.adapter.write.assert_not_called()

    def test_automatic_switch_off_leaves_separate_top_up_enabled(self):
        self.manager.start_automatic()
        self.manager.stop_automatic(include_top_up=False)
        self.assertEqual(self.manager.armed, {})
        self.top_up.disable.assert_not_called()

    def test_scope_switch_disarms_only_that_scope(self):
        self.manager.start_automatic()
        self.manager.disarm('battery', Control.CAPACITY)
        self.assertEqual(self.manager.armed['battery'], {Control.DISCHARGE})
        self.assertFalse(self.manager.capacity_control_enabled)

    def test_policy_change_keeps_automatic_management_enabled(self):
        self.manager.start_automatic()
        self.manager.disarm_for_policy_change({'capacity_target_w': 3000})
        self.assertTrue(self.manager.discharge_managed)

    def test_strategy_reports_live_decisions_and_clears_when_disarmed(self):
        self.assertEqual(self.manager.battery_strategy_state, 'inactive')
        self.manager.start_automatic()
        self.assertEqual(self.manager.battery_strategy_state, 'waiting')
        for strategy in (Strategy.PRESERVE, Strategy.SOLAR, Strategy.SELF_CONSUMPTION,
                         Strategy.CAPACITY, Strategy.DEGRADED):
            self.live.plan = BatteryPlan(strategy)
            self.assertEqual(self.manager.battery_strategy_state, strategy.value)
        self.manager.stop_automatic()
        # A previous plan must never appear as an active decision after Stop.
        self.assertEqual(self.manager.battery_strategy_state, 'inactive')

    def test_top_up_ownership_takes_priority_over_discharge_strategy(self):
        self.manager.start_automatic()
        self.live.plan = BatteryPlan(Strategy.SELF_CONSUMPTION)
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

    def test_top_up_power_change_does_not_disarm_discharge_management(self):
        self.manager.start_automatic()
        self.manager.disarm_for_policy_change({'top_up_charge_power_w': 500})
        self.assertTrue(self.manager.discharge_managed)
        self.manager.disarm_for_policy_change({'top_up_target_soc': 75})
        self.assertTrue(self.manager.discharge_managed)

    def test_capacity_status_keeps_other_batteries_available_during_recovery(self):
        self.manager.start_automatic()
        self.top_up.engaged = True
        self.top_up.status = 'Could not confirm charging stopped; retrying in 30s'
        self.assertTrue(self.manager.capacity_control_enabled)
        self.assertEqual(self.manager.capacity_status,
                         'Available on other eligible batteries while top-up releases its battery')
        self.live.plan = BatteryPlan(Strategy.CAPACITY, targets=(Target('other', 10, discharge_w=800),))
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

    def test_permission_loading_rejects_bad_record_and_preserves_good_units(self):
        options = {NATIVE_PERMITS: {'battery': asdict(PROOF), 'broken': {'unit_discharge_w': -1}}}
        with self.assertLogs('hems.control.manager', level='WARNING'):
            permissions = self.manager.load_permissions(('battery', 'broken'), options)
        self.assertEqual(permissions, {'battery': PROOF})

    async def test_acknowledgement_clears_uncertainty_without_rearming_or_writing(self):
        self.native._journal = {'battery': 'battery', 'setting': Setting.DISCHARGE_W}
        await self.manager.async_acknowledge('battery')
        self.assertEqual(self.manager.status['battery'], 'reconciled_disarmed')
        self.assertEqual(self.manager.armed, {})
        self.assertIsNone(self.native._journal)
        self.adapter.write.assert_not_called()

    def test_live_status_distinguishes_planned_confirmed_and_measured_peak_support(self):
        self.manager.start_automatic()
        self.live.plan = BatteryPlan(Strategy.CAPACITY, targets=(Target('battery', 10, discharge_w=500),))
        self.assertEqual(self.manager.battery_control_status,
                         'Peak protection \u00b7 no battery support confirmed')
        self.native.owned_capacity.add('battery')
        self.state.fleet = (replace(UNIT, max_discharge_w=500),)
        self.assertEqual(self.manager.battery_control_status,
                         'Peak support cap confirmed \u00b7 no discharge measured')
        self.state.fleet = (replace(self.state.fleet[0], ac=Reading(400, NOW)),)
        self.assertEqual(self.manager.battery_control_status,
                         'Batteries are helping limit quarter-hour import')
        self.assertEqual(self.manager.live_battery_strategy, Strategy.CAPACITY)
        self.manager.stop_automatic()
        self.assertIsNone(self.manager.live_battery_strategy)


if __name__ == '__main__':
    unittest.main()
