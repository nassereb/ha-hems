"""Read-boundary and coordinator wiring tests with real telemetry adapters."""

import support  # noqa: F401
import asyncio
from dataclasses import FrozenInstanceError
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, assessment
from hems.const import (
    AUTOMATIC_MANAGEMENT, GRID_POWER, IMPORT_ENERGY, MONTHLY_PEAK, NATIVE_DEMAND, TARIFF_REGISTER,
)
from hems.models.battery import DischargeCommand, WorkMode
from hems.planning.capacity import Risk
from hems.diagnostics import summary
from hems.settings import number_value

with home_assistant_boundaries():
    from hems.control.top_up import AWAITING_CHARGE_REQUEST
    from hems.coordinator import HemsCoordinator
    from hems.telemetry.marstek import MarstekTelemetry, valid_battery_selection


BINDINGS = {
    GRID_POWER: 'sensor.custom_grid', IMPORT_ENERGY: 'sensor.custom_import',
    NATIVE_DEMAND: 'sensor.custom_demand', MONTHLY_PEAK: 'sensor.custom_peak',
    TARIFF_REGISTER: 'sensor.custom_tariff',
}
ROLES = {
    'battery_soc': 'sensor.custom_soc', 'ac_power': 'sensor.custom_ac',
    'user_work_mode': 'select.custom_mode',
    'max_charge_power': 'number.custom_charge',
    'max_discharge_power': 'number.custom_discharge',
}
OPTIONS = {
    'battery_devices': ['battery'], 'measured_pv': 'sensor.custom_pv',
    'load_sources': {'washer_power': 'sensor.custom_washer'},
}


def state(value, unit=None, *, reported=NOW, **attributes):
    if unit is not None:
        attributes['unit_of_measurement'] = unit
    return SimpleNamespace(state=str(value), attributes=attributes, last_reported=reported)


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    def test_battery_selection_uses_compatibility_instead_of_fleet_size(self):
        incomplete = {key: value for key, value in ROLES.items() if key != 'max_discharge_power'}
        with patch(
            'hems.telemetry.marstek.roles',
            side_effect=lambda hass, device: incomplete if device == 'missing_cap' else ROLES,
        ):
            for size in (0, 1, 2, 3, 5):
                with self.subTest(size=size):
                    self.assertTrue(valid_battery_selection(self.hass, [str(i) for i in range(size)]))
            self.assertFalse(valid_battery_selection(self.hass, ['0', '0']))
            self.assertFalse(valid_battery_selection(self.hass, ['0', 'missing_cap']))

    def setUp(self):
        patches = [
            patch('hems.telemetry.marstek.roles', return_value=ROLES),
            patch('hems.telemetry.marstek.dr.async_get', create=True,
                  return_value=SimpleNamespace(async_get=lambda key: SimpleNamespace(
                      name_by_user='Battery', name='Battery'))),
            patch('hems.coordinator.dt_util.utcnow', return_value=NOW),
            patch('hems.coordinator.ZoneInfo', return_value=NOW.tzinfo),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.states = {
            'sensor.custom_grid': state('-0.8', 'kW'),
            'sensor.custom_import': state('123.5', 'kWh'),
            'sensor.custom_demand': state('2.1', 'kW'),
            'sensor.custom_peak': state('3.2', 'kW'),
            'sensor.custom_tariff': state('off_peak'),
            'sensor.custom_soc': state('65', '%'),
            'sensor.custom_ac': state('-0.2', 'kW'),
            'select.custom_mode': state('anti_feed', options=['anti_feed', 'manual']),
            'number.custom_charge': state('800', 'W', min=0, max=800, step=1),
            'number.custom_discharge': state('0', 'W', min=0, max=800, step=1),
            'sensor.custom_pv': state('1.5', 'kW'),
            'sensor.custom_washer': state('0.1', 'kW'),
        }
        self.get_state = Mock(side_effect=self.states.get)
        self.hass = SimpleNamespace(
            states=SimpleNamespace(get=self.get_state), config=SimpleNamespace(time_zone='UTC'),
            loop=SimpleNamespace(call_soon=Mock(return_value=SimpleNamespace(cancel=Mock()))),
        )
        self.monitor = self.coordinator()

    def read(self, now):
        with patch('hems.coordinator.dt_util.utcnow', return_value=now):
            self.monitor.refresh_snapshot()
        return self.monitor.data

    def test_collection_normalizes_units_and_keeps_source_report_times(self):
        reported = NOW - timedelta(seconds=5)
        self.states['sensor.custom_grid'] = state('-0.8', 'kW', reported=reported)
        snapshot = self.read(NOW)
        self.assertEqual(snapshot.evaluated_at, NOW)
        self.assertEqual(snapshot.meter.power.value, -800)
        self.assertEqual(snapshot.meter.power.reported_at, reported)
        self.assertEqual(snapshot.meter.imported_energy.value, 123500)
        self.assertEqual(snapshot.meter.native_demand.value, 2100)
        self.assertEqual(snapshot.meter.monthly_peak.value, 3200)
        self.assertEqual(snapshot.meter.tariff_register.value, 'off_peak')
        self.assertEqual(snapshot.fleet[0].ac.value, -200)
        self.assertEqual(snapshot.fleet[0].mode, WorkMode.SELF)
        self.assertEqual(snapshot.measured_pv.value, 1500)
        self.assertEqual(snapshot.appliances[0].power.value, 100)
        with self.assertRaises(FrozenInstanceError):
            snapshot.evaluated_at = reported

    def test_invalid_meter_values_stay_missing_instead_of_becoming_zero(self):
        cases = [None, state('unknown', 'W'), state('unavailable', 'W'),
                 state('bad', 'W'), state('NaN', 'W'), state('inf', 'W'),
                 state('20', 'A'), state('20'), state('20', 'W', restored=True)]
        for raw in cases:
            with self.subTest(raw=raw):
                if raw is None:
                    self.states.pop('sensor.custom_grid', None)
                else:
                    self.states['sensor.custom_grid'] = raw
                snapshot = self.read(NOW)
                self.assertIsNone(snapshot.meter.power)
                self.assertIsNotNone(snapshot.meter.imported_energy)

    def test_negative_import_counter_is_rejected_but_grid_export_is_valid(self):
        self.states['sensor.custom_import'] = state('-1', 'Wh')
        snapshot = self.read(NOW)
        self.assertIsNone(snapshot.meter.imported_energy)
        self.assertEqual(snapshot.meter.power.value, -800)

    def test_meter_age_boundaries_and_future_timestamps(self):
        for seconds, accepted in [(20, True), (21, False), (-1, False)]:
            with self.subTest(seconds=seconds):
                self.states['sensor.custom_grid'] = state(
                    '500', 'W', reported=NOW - timedelta(seconds=seconds))
                self.assertEqual(self.read(NOW).meter.power is not None, accepted)

    def test_each_adapter_preserves_its_existing_age_limit(self):
        later = NOW + timedelta(seconds=26)
        snapshot = self.read(later)
        self.assertIsNone(snapshot.meter.power)
        self.assertIsNone(snapshot.fleet[0].soc)
        self.assertIsNone(snapshot.fleet[0].ac)
        self.assertIsNotNone(snapshot.measured_pv)
        self.assertIsNotNone(snapshot.appliances[0].power)
        snapshot = self.read(NOW + timedelta(seconds=76))
        self.assertIsNone(snapshot.measured_pv)
        self.assertIsNone(snapshot.appliances[0].power)

    def test_missing_optional_sources_and_unbound_meter_are_supported(self):
        self.monitor = HemsCoordinator(self.hass, SimpleNamespace(data={}, options={}, entry_id='test'))
        snapshot = self.read(NOW)
        self.assertIsNone(snapshot.meter.power)
        self.assertIsNone(snapshot.meter.imported_energy)
        self.assertIsNone(snapshot.measured_pv)
        self.assertEqual(snapshot.fleet, ())
        self.assertEqual(len(snapshot.appliances), 3)
        self.assertTrue(all(load.power is None for load in snapshot.appliances))

    def test_read_always_collects_current_values_without_mutating_previous_snapshot(self):
        before = self.read(NOW)
        self.states['sensor.custom_grid'] = state('1000', 'W')
        self.states['sensor.custom_soc'] = state('70', '%')
        after = self.read(NOW)
        self.assertEqual(before.meter.power.value, -800)
        self.assertEqual(before.fleet[0].soc, 65)
        self.assertEqual(after.meter.power.value, 1000)
        self.assertEqual(after.fleet[0].soc, 70)

    def test_listener_entities_cover_all_configured_inputs(self):
        with patch('hems.coordinator.async_track_state_change_event') as track:
            self.monitor.start()
        household, batteries = track.call_args_list
        self.assertEqual(
            household.args[1], set(BINDINGS.values()) | {'sensor.custom_pv', 'sensor.custom_washer'},
        )
        self.assertEqual(batteries.args[1], set(ROLES.values()))

    def test_top_up_binds_charge_to_soc_separately_from_general_charge_cutoff(self):
        charging = {
            **ROLES, 'rs485_control_mode': 'switch.renamed_rs485',
            'force_mode': 'select.renamed_force', 'set_charge_power': 'number.renamed_power',
            'charge_to_soc': 'number.renamed_target',
            'charging_cutoff_capacity': 'number.renamed_general_cutoff',
        }
        with patch('hems.telemetry.marstek.roles', return_value=charging):
            telemetry = MarstekTelemetry(self.hass, OPTIONS['battery_devices'])
            controls = telemetry.top_up_controls()['battery']
            self.assertEqual(controls.soc_target, 'number.renamed_target')
            self.assertIn('number.renamed_target', telemetry.entity_ids)
        charging.pop('charge_to_soc')
        with patch('hems.telemetry.marstek.roles', return_value=charging):
            controls = telemetry.top_up_controls()['battery']
            self.assertIsNone(controls.soc_target)  # Stop controls remain usable.

    def coordinator(self):
        entry = SimpleNamespace(data=BINDINGS, options=OPTIONS, entry_id='test')
        coordinator = HemsCoordinator(self.hass, entry)
        coordinator._capacity = SimpleNamespace(
            observe=Mock(return_value=assessment()), configure_target=Mock())
        return coordinator

    def test_top_up_power_is_saved_applied_and_loaded_without_restoring_authority(self):
        coordinator = self.coordinator()
        def save(entry, *, options):
            entry.options = options
            return True
        self.hass.config_entries = SimpleNamespace(async_update_entry=Mock(side_effect=save))
        coordinator.set_number('top_up_charge_power_w', 500)
        coordinator.set_number('top_up_target_soc', 50)
        self.assertEqual(coordinator.config_entry.options['top_up_charge_power_w'], 500)
        self.assertEqual(coordinator.fleet.top_up_attributes()['configured_charge_power_w'], 500)
        self.assertEqual(coordinator.fleet.top_up_attributes()['target_charge_pct'], 50)
        reloaded = HemsCoordinator(self.hass, coordinator.config_entry)
        self.assertEqual(reloaded.fleet.top_up_attributes()['configured_charge_power_w'], 500)
        self.assertEqual(reloaded.fleet.top_up_attributes()['target_charge_pct'], 50)
        self.assertFalse(reloaded.fleet._top_up.enabled)

    def test_household_waiting_reason_explains_only_a_pending_charge_request(self):
        coordinator = self.coordinator()
        top_up = coordinator.fleet._top_up
        coordinator._charging.waiting_reason = 'Waiting for off-peak hours'

        top_up.status = AWAITING_CHARGE_REQUEST
        self.assertEqual(coordinator.top_up_status, 'Waiting for off-peak hours')

        top_up.status = 'Waiting for RS485 readings'
        self.assertEqual(coordinator.top_up_status, 'Waiting for RS485 readings')

    def test_refresh_collects_once_for_live_control(self):
        coordinator = self.coordinator()
        fleet = coordinator.fleet
        fleet._armed = {'battery'}
        with (
            patch.object(fleet._telemetry, 'batteries', wraps=fleet._telemetry.batteries) as read,
            patch.object(fleet, 'apply_discharge', wraps=fleet.apply_discharge) as apply,
        ):
            coordinator.refresh_snapshot()
        read.assert_called_once_with(NOW)
        frame = apply.call_args.args[0]
        self.assertEqual(frame.batteries, coordinator.data.fleet)
        self.assertEqual(frame.now, coordinator.data.evaluated_at)

    def test_fleet_distributes_one_requested_discharge_ceiling(self):
        self.states[BINDINGS[GRID_POWER]] = state(3000, 'W')
        self.states[ROLES['ac_power']] = state(0, 'W')
        devices = ('battery', 'garage', 'shed')
        roles_by_device = {}
        for device in devices:
            roles_by_device[device] = {}
            for role, entity in ROLES.items():
                bound = f'{entity}_{device}'
                self.states[bound] = self.states[entity]
                roles_by_device[device][role] = bound

        def save(entry, *, options):
            entry.options = options
            return True

        self.hass.config_entries = SimpleNamespace(async_update_entry=save)
        self.hass.services = SimpleNamespace(has_service=lambda *args: True)
        entry = SimpleNamespace(
            data=BINDINGS, options={**OPTIONS, 'battery_devices': devices, 'capacity_protection': False},
            entry_id='test',
        )
        with (
            patch('hems.telemetry.marstek.roles', side_effect=lambda hass, key: roles_by_device[key]),
            patch('hems.control.executor.dt_util.utcnow', return_value=NOW),
        ):
            coordinator = HemsCoordinator(self.hass, entry)
            coordinator.start_automatic()
            coordinator.set_max_discharge(1000)
            self.assertEqual(coordinator.data.live.authorized_discharge_w, 1000)
            self.assertEqual(
                [target.discharge_w for target in coordinator.data.live.plan.targets], [800, 200, 0],
            )

            entry.options = {**entry.options, 'discharge_limits': {'site_w': 900}}
            coordinator.set_max_discharge(1000)
            self.assertEqual(coordinator.data.live.authorized_discharge_w, 900)
            self.assertEqual(
                [target.discharge_w for target in coordinator.data.live.plan.targets], [800, 100, 0],
            )

            coordinator.set_max_discharge(0)
            self.assertEqual(coordinator.data.live.authorized_discharge_w, 0)
            self.assertTrue(all(target.discharge_w == 0 for target in coordinator.data.live.plan.targets))

    async def test_first_peak_write_after_reload_waits_for_publication_and_fresh_reports(self):
        now = NOW
        clock = patch('hems.control.executor.dt_util.utcnow', side_effect=lambda: now)
        clock.start()
        self.addCleanup(clock.stop)
        self.hass.is_stopping = False
        self.hass.async_create_background_task = lambda coro, name: asyncio.Task(
            coro, loop=asyncio.get_running_loop(), name=name, eager_start=True,
        )
        write = AsyncMock()
        self.hass.services = SimpleNamespace(has_service=lambda *args: True, async_call=write)
        self.hass.config_entries = SimpleNamespace(async_update_entry=Mock(
            side_effect=lambda entry, *, options: setattr(entry, 'options', options),
        ))
        coordinator = self.coordinator()
        self.addAsyncCleanup(coordinator.async_stop)
        coordinator.config_entry.options = {**OPTIONS, AUTOMATIC_MANAGEMENT: True}
        self.assertIsNone(coordinator.data)

        now = NOW + timedelta(seconds=5)
        self.states[ROLES['ac_power']] = state(0, 'W')  # Still from before the reload cutoff.
        self.states[BINDINGS[GRID_POWER]] = state(3000, 'W', reported=now)
        cap_entity = ROLES['max_discharge_power']

        def report_cap(watts, reported):
            self.states[cap_entity] = state(watts, 'W', reported=reported, min=0, max=800, step=1)

        report_cap(0, now)
        fleet = coordinator.fleet
        native = fleet._native
        with patch('hems.coordinator.dt_util.utcnow', side_effect=lambda: now):
            coordinator.refresh_snapshot()
        await native._task
        write.assert_not_awaited()
        self.assertFalse(native.busy)
        self.assertIsNone(native.discharge_request)

        coordinator.stop_automatic()
        coordinator.start_automatic()
        self.assertTrue(fleet.discharge_active)

        now += timedelta(seconds=1)
        self.states[ROLES['ac_power']] = state(0, 'W', reported=now)
        confirmed_at = now + timedelta(seconds=6)

        def confirm(domain, service, data, **kwargs):
            report_cap(data['value'], confirmed_at)
            self.states[ROLES['ac_power']] = state(data['value'], 'W', reported=confirmed_at)

        write.side_effect = confirm
        # Give the queued write a different peak forecast from the one already published.
        coordinator._capacity.observe.return_value = assessment(predicted=3500)
        with patch('hems.coordinator.dt_util.utcnow', side_effect=lambda: now):
            coordinator.refresh_snapshot()
        self.assertEqual(native.discharge_request, DischargeCommand('battery', 800, peak=True))
        with (
            patch('hems.control.executor.dt_util.utcnow', side_effect=(now, now, confirmed_at, confirmed_at)),
            patch.object(fleet._telemetry, 'batteries', wraps=fleet._telemetry.batteries) as read,
        ):
            await native._task
        read.assert_called_once_with(now)
        write.assert_awaited_once()
        self.assertEqual(write.await_args.args, ('number', 'set_value', {'entity_id': cap_entity, 'value': 800}))
        self.assertEqual(fleet.last_confirmed_w, {'battery': 800})
        self.assertFalse(native.busy)

    def test_peak_reserve_is_saved_and_loaded_after_setup(self):
        coordinator = self.coordinator()
        def save(entry, *, options):
            entry.options = options
            return True
        self.hass.config_entries = SimpleNamespace(async_update_entry=Mock(side_effect=save))
        coordinator.set_number('peak_soc_reserve', 30)
        reloaded = HemsCoordinator(self.hass, coordinator.config_entry)
        self.assertEqual(number_value(reloaded.config_entry.options, 'peak_soc_reserve'), 30)
        self.assertFalse(reloaded.fleet.discharge_active)

    def test_executor_precheck_reads_new_values_instead_of_published_data(self):
        coordinator = self.coordinator()
        coordinator._capacity.observe.return_value = assessment(Risk.WITHIN_TARGET)
        coordinator.refresh_snapshot()
        published = coordinator.data
        self.states['sensor.custom_grid'] = state('700', 'W')
        self.states['sensor.custom_soc'] = state('72', '%')
        frame = coordinator.fleet._read_fleet(NOW)
        goal, _ = coordinator._recheck_discharge(NOW, coordinator.fleet.discharge_power(frame))
        self.assertEqual(goal.watts, 700)
        self.assertEqual(frame.batteries[0].soc, 72)
        self.assertIs(coordinator.data, published)
        self.assertEqual(published.meter.power.value, -800)
        self.states.pop('sensor.custom_import')
        self.assertEqual(
            coordinator._recheck_discharge(NOW, coordinator.fleet.discharge_power(frame))[0].strategy.value,
            'degraded',
        )

    def test_appliance_measurements_are_visible_but_do_not_affect_live_battery_inputs(self):
        self.read(NOW)
        expected = self.monitor.fleet._read_fleet(NOW)
        for watts in ['2300', '0', 'unavailable']:
            with self.subTest(watts=watts):
                self.states['sensor.custom_washer'] = state(watts, 'W')
                self.assertEqual(self.monitor.fleet._read_fleet(NOW), expected)
                snapshot = self.read(NOW)
                if watts != 'unavailable':
                    self.assertEqual(snapshot.appliances[0].power.value, float(watts))
                else:
                    self.assertIsNone(snapshot.appliances[0].power)

    def test_readiness_uses_washer_state_after_removing_retired_load(self):
        self.states['sensor.washer_status'] = state('run')
        options = {**OPTIONS, 'load_sources': {
            **OPTIONS['load_sources'], 'washer_status': 'sensor.washer_status',
        }}
        entry = SimpleNamespace(data=BINDINGS, options=options, entry_id='test')
        coordinator = HemsCoordinator(self.hass, entry)
        coordinator.refresh_snapshot()
        status = summary(coordinator)['integration_status']
        self.assertEqual(set(status), {'HomeWizard', 'Marstek Modbus', 'Home Connect'})
        self.assertEqual(status['Home Connect'], 'Washer state available')

if __name__ == '__main__':
    unittest.main()
