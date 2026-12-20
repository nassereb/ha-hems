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
from hems.diagnostics import summary
from hems.settings import number_value, update_number

with home_assistant_boundaries():
    from hems.coordinator import HemsCoordinator
    from hems.telemetry.collector import HemsTelemetry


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
        self.telemetry = HemsTelemetry(self.hass, BINDINGS, OPTIONS)

    def test_collection_normalizes_units_and_keeps_source_report_times(self):
        reported = NOW - timedelta(seconds=5)
        self.states['sensor.custom_grid'] = state('-0.8', 'kW', reported=reported)
        snapshot = self.telemetry.read(NOW)
        self.assertEqual(snapshot.observed_at, NOW)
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
            snapshot.observed_at = reported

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
                snapshot = self.telemetry.read(NOW)
                self.assertIsNone(snapshot.meter.power)
                self.assertIsNotNone(snapshot.meter.imported_energy)

    def test_negative_import_counter_is_rejected_but_grid_export_is_valid(self):
        self.states['sensor.custom_import'] = state('-1', 'Wh')
        snapshot = self.telemetry.read(NOW)
        self.assertIsNone(snapshot.meter.imported_energy)
        self.assertEqual(snapshot.meter.power.value, -800)

    def test_meter_age_boundaries_and_future_timestamps(self):
        for seconds, accepted in [(20, True), (21, False), (-1, False)]:
            with self.subTest(seconds=seconds):
                self.states['sensor.custom_grid'] = state(
                    '500', 'W', reported=NOW - timedelta(seconds=seconds))
                self.assertEqual(self.telemetry.read(NOW).meter.power is not None, accepted)

    def test_each_adapter_preserves_its_existing_age_limit(self):
        later = NOW + timedelta(seconds=26)
        snapshot = self.telemetry.read(later)
        self.assertIsNone(snapshot.meter.power)
        self.assertIsNone(snapshot.fleet[0].soc)
        self.assertIsNone(snapshot.fleet[0].ac)
        self.assertIsNotNone(snapshot.measured_pv)
        self.assertIsNotNone(snapshot.appliances[0].power)
        snapshot = self.telemetry.read(NOW + timedelta(seconds=76))
        self.assertIsNone(snapshot.measured_pv)
        self.assertIsNone(snapshot.appliances[0].power)

    def test_missing_optional_sources_and_unbound_meter_are_supported(self):
        telemetry = HemsTelemetry(self.hass, {}, {})
        snapshot = telemetry.read(NOW)
        self.assertIsNone(snapshot.meter.power)
        self.assertIsNone(snapshot.meter.imported_energy)
        self.assertIsNone(snapshot.measured_pv)
        self.assertEqual(snapshot.fleet, ())
        self.assertEqual(len(snapshot.appliances), 3)
        self.assertTrue(all(load.power is None for load in snapshot.appliances))

    def test_read_always_collects_current_values_without_mutating_previous_snapshot(self):
        before = self.telemetry.read(NOW)
        self.states['sensor.custom_grid'] = state('1000', 'W')
        self.states['sensor.custom_soc'] = state('70', '%')
        after = self.telemetry.read(NOW)
        self.assertEqual(before.meter.power.value, -800)
        self.assertEqual(before.fleet[0].soc, 65)
        self.assertEqual(after.meter.power.value, 1000)
        self.assertEqual(after.fleet[0].soc, 70)

    def test_listener_entities_cover_all_configured_inputs(self):
        expected = set(BINDINGS.values()) | set(ROLES.values()) | {
            'sensor.custom_pv', 'sensor.custom_washer',
        }
        self.assertEqual(self.telemetry.entity_ids, expected)

    def test_top_up_binds_charge_to_soc_separately_from_general_charge_cutoff(self):
        charging = {
            **ROLES, 'rs485_control_mode': 'switch.renamed_rs485',
            'force_mode': 'select.renamed_force', 'set_charge_power': 'number.renamed_power',
            'charge_to_soc': 'number.renamed_target',
            'charging_cutoff_capacity': 'number.renamed_general_cutoff',
        }
        with patch('hems.telemetry.marstek.roles', return_value=charging):
            telemetry = HemsTelemetry(self.hass, BINDINGS, OPTIONS).marstek
            controls = telemetry.top_up_controls()['battery']
            self.assertEqual(controls.soc_target, 'number.renamed_target')
            self.assertIn('number.renamed_target', telemetry.entity_ids)
        charging.pop('charge_to_soc')
        with patch('hems.telemetry.marstek.roles', return_value=charging):
            controls = self.telemetry.marstek.top_up_controls()['battery']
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
        coordinator.update_options({
            **OPTIONS, 'top_up_charge_power_w': 500, 'top_up_target_soc': 75})
        self.assertEqual(coordinator.config_entry.options['top_up_charge_power_w'], 500)
        self.assertEqual(coordinator.top_up.configured_charge_w, 500)
        self.assertEqual(coordinator.top_up.target_soc, 75)
        reloaded = HemsCoordinator(self.hass, coordinator.config_entry)
        self.assertEqual(reloaded.top_up.configured_charge_w, 500)
        self.assertEqual(reloaded.top_up.target_soc, 75)
        self.assertFalse(reloaded.top_up.enabled)

    def test_refresh_collects_once_for_live_control(self):
        coordinator = self.coordinator()
        coordinator.native.armed = {'battery'}
        coordinator.native.prepare = Mock(return_value=False)
        with patch.object(coordinator.telemetry, 'read', wraps=coordinator.telemetry.read) as read:
            coordinator.refresh_snapshot()
        read.assert_called_once_with(NOW)
        frame = coordinator.native.prepare.call_args.args[0]
        self.assertIs(frame.grid, coordinator.data.meter.power)
        self.assertEqual(frame.now, coordinator.data.evaluated_at)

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
        self.addAsyncCleanup(coordinator.native.async_close)
        coordinator.config_entry.options = {**OPTIONS, AUTOMATIC_MANAGEMENT: True}
        self.assertIsNone(coordinator.data)

        now = NOW + timedelta(seconds=5)
        self.states[ROLES['ac_power']] = state(0, 'W')  # Still from before the reload cutoff.
        self.states[BINDINGS[GRID_POWER]] = state(3000, 'W', reported=now)
        cap_entity = ROLES['max_discharge_power']

        def report_cap(watts, reported):
            self.states[cap_entity] = state(watts, 'W', reported=reported, min=0, max=800, step=1)

        report_cap(0, now)
        native = coordinator.native
        with patch('hems.coordinator.dt_util.utcnow', side_effect=lambda: now):
            coordinator.refresh_snapshot()
        await native._task
        write.assert_not_awaited()
        self.assertFalse(native.busy)
        self.assertIsNone(native.discharge_request)

        coordinator.battery_control.stop_automatic(include_top_up=False)
        coordinator.battery_control.start_automatic()
        self.assertTrue(native.active)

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
            patch.object(coordinator.telemetry, 'read', wraps=coordinator.telemetry.read) as read,
        ):
            await native._task
        read.assert_called_once_with(now)
        write.assert_awaited_once()
        self.assertEqual(write.await_args.args, ('number', 'set_value', {'entity_id': cap_entity, 'value': 800}))
        self.assertEqual(native.last_confirmed_w, {'battery': 800})
        self.assertFalse(native.busy)

    def test_peak_reserve_is_saved_and_loaded_after_setup(self):
        coordinator = self.coordinator()
        def save(entry, *, options):
            entry.options = options
            return True
        self.hass.config_entries = SimpleNamespace(async_update_entry=Mock(side_effect=save))
        coordinator.update_options(update_number(OPTIONS, 'peak_soc_reserve', 30))
        reloaded = HemsCoordinator(self.hass, coordinator.config_entry)
        self.assertEqual(number_value(reloaded.config_entry.options, 'peak_soc_reserve'), 30)
        self.assertFalse(reloaded.native.active)

    def test_executor_precheck_reads_new_values_instead_of_published_data(self):
        coordinator = self.coordinator()
        coordinator.refresh_snapshot()
        published = coordinator.data
        self.states['sensor.custom_grid'] = state('700', 'W')
        self.states['sensor.custom_soc'] = state('72', '%')
        frame = coordinator._live_frame(NOW)
        self.assertEqual(frame.grid.value, 700)
        self.assertEqual(frame.batteries[0].soc, 72)
        self.assertIs(coordinator.data, published)
        self.assertEqual(published.meter.power.value, -800)
        self.states.pop('sensor.custom_import')
        self.assertEqual(coordinator._live_frame(NOW).capacity_risk.value, 'stale')

    def test_appliance_measurements_are_visible_but_do_not_affect_live_battery_inputs(self):
        coordinator = self.coordinator()
        expected = coordinator._live_frame(NOW)
        for watts in ['2300', '0', 'unavailable']:
            with self.subTest(watts=watts):
                self.states['sensor.custom_washer'] = state(watts, 'W')
                self.assertEqual(coordinator._live_frame(NOW), expected)
                snapshot = coordinator.telemetry.read(NOW)
                if watts != 'unavailable':
                    self.assertEqual(snapshot.appliances[0].power.value, float(watts))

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
