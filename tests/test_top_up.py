"""Configurable top-up power/target: settings, admission, commands, and safe release."""

import support  # noqa: F401
import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, UNIT, assessment
from hems.const import DEFAULT_TOP_UP_POWER_W, TOP_UP_POWER, TOP_UP_TARGET
from hems.models.readings import Reading
from hems.settings import number_value, update_number
from hems.planning.capacity import Risk

with home_assistant_boundaries():
    from homeassistant.exceptions import HomeAssistantError
    from hems.control.top_up import OffPeakTopUp, TopUpFrame, next_battery
    from hems.control.executor import MarstekServiceAdapter
    from hems.telemetry.marstek import TopUpControls


CONTROLS = TopUpControls('switch.force', 'number.force_power', 'select.force_mode', 'number.charge_limit')


def frame(grid=1900, ac=0, cap=1200):
    units = tuple(replace(UNIT, key=str(i), soc=20, max_charge_w=cap,
                          ac=Reading(ac if i == 0 else 0, NOW)) for i in range(3))
    capacity = replace(assessment(Risk.WITHIN_TARGET), remaining_allowed_average_w=2500)
    return TopUpFrame(NOW, units, Reading(grid, NOW), capacity, False)


class TopUpPowerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = patch('hems.control.top_up.dt_util.utcnow', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
        self.telemetry = SimpleNamespace(names={'0': 'Battery'},
                                         top_up_controls=lambda: {'0': CONTROLS})
        self.adapter = MarstekServiceAdapter(self.hass, self.telemetry)
        self.top_up = OffPeakTopUp(self.hass, self.telemetry, self.adapter, NOW.tzinfo,
                                   Mock(), charge_w=500)
        self.top_up._bindings = {str(i): CONTROLS for i in range(3)}
        self.top_up._frame = frame()

    def test_setting_default_and_validation(self):
        self.assertEqual(number_value({}, TOP_UP_POWER), DEFAULT_TOP_UP_POWER_W)
        original = {'unrelated': True}
        updated = update_number(original, TOP_UP_POWER, 500)
        self.assertEqual(number_value(updated, TOP_UP_POWER), 500)
        self.assertEqual(original, {'unrelated': True})
        for value in [100, 800, 801, 1500, 2500]:
            self.assertEqual(number_value(update_number({}, TOP_UP_POWER, value), TOP_UP_POWER), value)
        for invalid in [0, 99, 2501, 500.5, True, float('nan'), float('inf')]:
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                update_number({}, TOP_UP_POWER, invalid)

    def test_headroom_uses_selected_power_and_existing_charging(self):
        self.assertTrue(frame().has_headroom(NOW, charge_w=500))
        self.assertFalse(frame().has_headroom(NOW, charge_w=800))
        self.assertTrue(frame(grid=2200).has_headroom(NOW, 300, charge_w=500))
        self.assertFalse(frame(grid=2200).has_headroom(NOW, 300, charge_w=800))
        self.assertFalse(frame().has_headroom(NOW + timedelta(seconds=21), charge_w=500))

    def test_target_default_bounds_and_atomic_configuration(self):
        self.assertEqual(number_value({}, TOP_UP_TARGET), 40)
        self.assertEqual(self.top_up.target_soc, 40)
        for value in (10, 40, 67, 100):
            self.assertEqual(number_value(update_number({}, TOP_UP_TARGET, value), TOP_UP_TARGET), value)
        for invalid in (0, 9, 101, 60.5, True, float('nan'), float('inf')):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self.top_up.configure(600, target_soc=invalid)
            self.assertEqual(self.top_up.configured_charge_w, 500)
            self.assertEqual(self.top_up.target_soc, 40)

    def test_target_changes_eligibility_and_clamps_the_last_step(self):
        units = tuple(replace(unit, soc=70) for unit in frame().batteries)
        self.assertIsNone(next_battery(units))
        self.assertEqual(next_battery(units, 80), ('0', 75))
        self.assertEqual(next_battery(units, 73), ('0', 73))
        self.assertIsNone(next_battery(units, 70))
        invalid = (replace(units[0], soc=None), replace(units[1], soc=-1), units[2])
        self.assertEqual(next_battery(invalid, 80), ('2', 75))

    def test_completion_status_uses_configured_target(self):
        self.top_up.configure(500, target_soc=67)
        self.top_up.enabled = True
        self.top_up._value = Mock(return_value='off')
        complete = replace(frame(), batteries=tuple(
            replace(unit, soc=70) for unit in frame().batteries))
        self.top_up.observe(complete)
        self.assertEqual(self.top_up.status, 'All batteries at or above 67%')
        self.assertIsNone(self.top_up._task)

    async def test_lowering_target_stops_an_active_step_without_a_sensor_update(self):
        self.top_up.enabled = True
        self.top_up._owned = '0'
        self.top_up._session_charge_w = 500
        self.top_up._in_window = Mock(return_value=True)
        self.top_up._fleet_idle = Mock(return_value=True)
        self.top_up._prepare_charge_limit = AsyncMock(return_value=500)
        self.top_up._wait = AsyncMock()
        self.top_up._write = AsyncMock(return_value=NOW)
        self.top_up._confirmed = Mock(return_value=True)
        self.top_up._power_confirmed = Mock(return_value=True)
        self.top_up._charge_ceiling_is_set = Mock(return_value=True)
        values = {CONTROLS.control: 'on', CONTROLS.mode: 'charge', CONTROLS.power: '500'}
        self.top_up._value = Mock(side_effect=lambda entity, now: values[entity])
        self.top_up._release = AsyncMock()
        task = asyncio.create_task(self.top_up._run('0', 25))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(self.top_up.status, 'Charging')
        self.top_up.configure(500, target_soc=15)  # Battery is already at 20%.
        await asyncio.wait_for(task, timeout=1)
        self.top_up._release.assert_awaited_once_with('0', CONTROLS)
        self.assertFalse(self.top_up._blocked)

    async def test_lowered_target_prevents_a_queued_step_from_starting(self):
        self.top_up._owned = '0'
        self.top_up._may_continue = Mock(return_value=True)
        self.top_up._write = AsyncMock()
        self.top_up.configure(500, target_soc=15)
        await self.top_up._run('0', 25)
        self.top_up._write.assert_not_awaited()
        self.assertIsNone(self.top_up._owned)

    def test_start_captures_power_and_changes_apply_to_next_step(self):
        def create_task(coro, name):
            coro.close()  # Inspect admission without running a hardware session.
            return object()
        self.hass.async_create_background_task = create_task
        self.top_up.enabled = True
        self.top_up._value = Mock(return_value='off')
        self.top_up._in_window = Mock(return_value=True)
        self.top_up.observe(frame())
        self.assertEqual(self.top_up.status, 'Starting top-up')
        self.assertEqual(self.top_up.charge_w, 500)
        self.top_up.configure(600)
        self.assertEqual(self.top_up.configured_charge_w, 600)
        self.assertEqual(self.top_up.charge_w, 500)

    def test_observed_power_checks_use_session_power(self):
        self.top_up._frame = frame(ac=-450)
        self.assertTrue(self.top_up._power_confirmed('0', NOW - timedelta(seconds=1), charging=True))
        self.top_up._frame = frame(ac=-600)
        self.assertFalse(self.top_up._power_confirmed('0', NOW - timedelta(seconds=1), charging=True))
        with self.assertRaisesRegex(HomeAssistantError, 'exceeded'):
            self.top_up._check_ac_limit('0')

    async def test_native_cap_is_lowered_to_selected_power(self):
        self.top_up._write = AsyncMock(return_value=NOW)
        self.top_up._wait = AsyncMock()
        self.assertEqual(await self.top_up._prepare_charge_limit('0', CONTROLS), 500)
        self.assertEqual(self.top_up.temporary_charge_limit, ('0', 1200, 500))
        self.top_up._write.assert_awaited_once_with('0', CONTROLS, CONTROLS.charge_limit,
                                                   'set_value', value=500)

    async def test_stricter_native_cap_is_preserved(self):
        self.top_up._frame = frame(cap=300)
        self.top_up._write = AsyncMock()
        self.top_up._charge_ceiling_is_set = Mock(return_value=True)
        self.assertEqual(await self.top_up._prepare_charge_limit('0', CONTROLS), 300)
        self.top_up._write.assert_not_awaited()
        self.assertIsNone(self.top_up.temporary_charge_limit)

    async def test_adapter_accepts_only_the_validated_selected_force_power(self):
        await self.adapter.write_top_up('0', CONTROLS, CONTROLS.power, 'set_value',
                                         charge_w=500, value=500)
        call = self.hass.services.async_call.call_args
        self.assertEqual(call.args[2], {'entity_id': CONTROLS.power, 'value': 500})
        for selected, requested in [(500, 800), (500, 600), (2501, 2501), (99, 99), (True, True)]:
            self.hass.services.async_call.reset_mock()
            with self.subTest(selected=selected, requested=requested):
                with self.assertRaises(HomeAssistantError):
                    await self.adapter.write_top_up('0', CONTROLS, CONTROLS.power, 'set_value',
                                                     charge_w=selected, value=requested)
                self.hass.services.async_call.assert_not_awaited()

    async def test_high_power_setting_reaches_adapter_and_preserves_stricter_native_cap(self):
        self.top_up.configure(2500)
        await self.top_up._write('0', CONTROLS, CONTROLS.power, 'set_value', value=2500)
        self.assertEqual(self.hass.services.async_call.call_args.args[2]['value'], 2500)
        self.top_up._charge_ceiling_is_set = Mock(return_value=True)
        self.assertEqual(await self.top_up._prepare_charge_limit('0', CONTROLS), 1200)
        self.assertIsNone(self.top_up.temporary_charge_limit)

    def test_high_power_uses_matching_headroom_and_measured_power_checks(self):
        self.top_up.configure(2500)
        self.assertFalse(frame().has_headroom(NOW, charge_w=2500))
        roomy = replace(frame(grid=900), capacity=replace(
            frame().capacity, target_w=3500, remaining_allowed_average_w=3500))
        self.assertTrue(roomy.has_headroom(NOW, charge_w=2500))
        self.top_up._frame = frame(ac=-2400)
        self.assertTrue(self.top_up._power_confirmed('0', NOW - timedelta(seconds=1), charging=True))
        self.top_up._frame = frame(ac=-2600)
        with self.assertRaisesRegex(HomeAssistantError, 'exceeded'):
            self.top_up._check_ac_limit('0')

    async def test_adapter_allows_matching_temporary_cap_and_restoration(self):
        unit = replace(UNIT, key='0', max_charge_w=500)
        self.telemetry.batteries = lambda now: (unit,)
        self.hass.states = SimpleNamespace(get=lambda entity: SimpleNamespace(state='off'))
        await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                         charge_w=500, value=500)
        await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                         charge_w=500, value=800, restore_from=500)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        with self.assertRaises(HomeAssistantError):
            await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                             charge_w=500, value=800, restore_from=800)

    async def test_release_restores_original_limit_using_active_step_power(self):
        self.top_up._owned = '0'
        self.top_up._session_charge_w = 500
        self.top_up.temporary_charge_limit = ('0', 1200, 500)
        self.top_up.configure(600)
        self.top_up._value = Mock(side_effect=lambda entity, now: '500' if entity == CONTROLS.charge_limit else 'off')
        self.top_up._wait = AsyncMock()
        writes = []
        async def write(key, controls, entity, service, **data):
            writes.append((entity, service, data, self.top_up.charge_w))
            return NOW
        self.top_up._write = write
        await self.top_up._release('0', CONTROLS)
        self.assertIn((CONTROLS.charge_limit, 'set_value', {'value': 1200, 'restore_from': 500}, 500), writes)
        self.assertIsNone(self.top_up.temporary_charge_limit)
        self.assertEqual(self.top_up.charge_w, 600)
        self.assertFalse(self.top_up.engaged)

    async def test_run_sends_selected_power_and_releases_when_continuation_stops(self):
        self.top_up._session_charge_w = 500
        self.top_up._owned = '0'
        self.top_up._may_continue = Mock(side_effect=[True, True, False])
        self.top_up._prepare_charge_limit = AsyncMock(return_value=500)
        async def wait(check, *args):
            self.assertTrue(check())
        self.top_up._wait = AsyncMock(side_effect=wait)
        self.top_up._confirmed = Mock(side_effect=lambda entity, expected, after: True)
        self.top_up._power_confirmed = Mock(return_value=True)
        self.top_up._charge_ceiling_is_set = Mock(return_value=True)
        values = {CONTROLS.control: 'on', CONTROLS.mode: 'charge', CONTROLS.power: '500'}
        self.top_up._value = Mock(side_effect=lambda entity, now: values[entity])
        self.top_up._release = AsyncMock()
        async def write(*args, **kwargs):
            self.top_up.configure(600)  # Simulate changing the setting during this step.
            return NOW
        self.top_up._write = AsyncMock(side_effect=write)
        await self.top_up._run('0', 25)
        self.top_up._write.assert_any_await('0', CONTROLS, CONTROLS.power, 'set_value', value=500)
        self.top_up._confirmed.assert_any_call(CONTROLS.power, 500, NOW)
        self.top_up._release.assert_awaited_once_with('0', CONTROLS)
        self.assertEqual(self.top_up.configured_charge_w, 600)
        self.assertEqual(self.top_up.charge_w, 500)

    async def test_write_passes_session_power_to_service_adapter(self):
        self.top_up._session_charge_w = 500
        self.top_up.configure(600)
        await self.top_up._write('0', CONTROLS, CONTROLS.power, 'set_value', value=500)
        self.assertEqual(self.hass.services.async_call.call_args.args[2]['value'], 500)


if __name__ == '__main__':
    unittest.main()
