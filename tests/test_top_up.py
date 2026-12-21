"""Configurable top-up power/target: settings, admission, commands, and safe release."""

import support  # noqa: F401
import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import NOW, UNIT, DischargeHarness, assessment
from hems.const import DEFAULT_TOP_UP_POWER_W, TOP_UP_POWER, TOP_UP_TARGET
from hems.models.readings import MeterSnapshot, Reading
from hems.settings import number_value, update_number
from hems.planning.capacity import CapacityAssessment, CapacityEngine, Risk
from hems.models.battery import Battery, DischargeCommand, DischargeLimits, NativeRange, Setting, Strategy, WorkMode
from hems.models.charging import ChargeActivity, ChargeRequest
from hems.planning.charging import ChargeInputs, ChargingPolicy
from hems.planning.capacity import quarter_at

with home_assistant_boundaries():
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from hems.control.top_up import AWAITING_CHARGE_REQUEST, TopUpController, TopUpFrame, next_battery
    from hems.control.executor import NativeExecutor
    from hems.control.marstek_adapter import MarstekServiceAdapter
    from hems.telemetry.marstek import TopUpControls


CONTROLS = TopUpControls('switch.force', 'number.force_power', 'select.force_mode',
                         'number.charge_limit', 'number.charge_to_soc')


@dataclass(frozen=True)
class ChargingScenario:
    now: datetime
    batteries: tuple[Battery, ...]
    grid: Reading[float] | None
    capacity: CapacityAssessment
    native_busy: bool

    def has_headroom(self, now, charging_w=0, *, charge_w):
        activity = ChargeActivity(charge_w, None, False, not self.native_busy)
        return ChargeInputs(self.now, self.grid, self.capacity, activity).has_headroom(now, charging_w)

    def battery_frame(self, controller, policy):
        activity = controller.activity(self.batteries, available=not self.native_busy)
        request = policy.observe(
            ChargeInputs(self.now, self.grid, self.capacity, activity), target_soc=controller.target_soc,
        )
        return TopUpFrame(self.now, self.batteries, self.native_busy, request)


def frame(grid=1900, ac=0, cap=1200):
    units = tuple(replace(UNIT, key=str(i), soc=20, max_charge_w=cap,
                          ac=Reading(ac if i == 0 else 0, NOW)) for i in range(3))
    capacity = replace(assessment(Risk.WITHIN_TARGET), remaining_allowed_average_w=2500)
    return ChargingScenario(NOW, units, Reading(grid, NOW), capacity, False)


class TopUpPowerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = patch('hems.control.top_up.dt_util.utcnow', return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        adapter_clock = patch('hems.control.executor.dt_util.utcnow', return_value=NOW)
        adapter_clock.start()
        self.addCleanup(adapter_clock.stop)
        self.hass = SimpleNamespace(services=SimpleNamespace(async_call=AsyncMock()))
        self.hass.states = SimpleNamespace(get=lambda entity: SimpleNamespace(
            state='100', last_reported=NOW, attributes={'min': 12, 'max': 100, 'step': 1})
            if entity == CONTROLS.soc_target else None)
        self.telemetry = SimpleNamespace(names={'0': 'Battery'},
                                         top_up_controls=lambda: {'0': CONTROLS},
                                         control_entity=lambda key, setting: 'select.work_mode')
        self.adapter = MarstekServiceAdapter(self.hass, self.telemetry)
        self.top_up = TopUpController(self.hass, self.telemetry, self.adapter,
                                   Mock(), charge_w=500)
        self.top_up._bindings = {str(i): CONTROLS for i in range(3)}
        self.policy = ChargingPolicy(NOW.tzinfo)
        self.policy._in_window = Mock(return_value=True)
        self.top_up._frame = self.battery_frame(frame())

    def battery_frame(self, scenario):
        return scenario.battery_frame(self.top_up, self.policy)

    def test_top_up_uses_all_configured_batteries_at_any_fleet_size(self):
        def capture(coro, name):
            coro.close()
            return object()

        self.hass.async_create_background_task = capture
        end = NOW + timedelta(seconds=10)
        request = ChargeRequest(50, 500, end, end)
        for size in (1, 2, 5):
            with self.subTest(size=size):
                keys = [str(i) for i in range(size)]
                bindings = dict.fromkeys(keys, CONTROLS)
                self.telemetry.names = {key: f'Battery {key}' for key in keys}
                self.telemetry.top_up_controls = lambda: bindings
                controller = TopUpController(self.hass, self.telemetry, self.adapter, Mock(), target_soc=50)
                controller._value = Mock(return_value='off')
                controller.enable()

                batteries = tuple(replace(UNIT, key=key, soc=50) for key in keys)
                controller.observe(TopUpFrame(NOW, batteries[:-1], False, request))
                self.assertEqual(controller.status, 'Waiting for batteries to be idle')
                self.assertIsNone(controller._task)

                controller.observe(TopUpFrame(NOW, batteries, False, request))
                self.assertEqual(controller.status, 'All batteries at or above 50%')

                batteries = (*batteries[:-1], replace(batteries[-1], soc=20))
                controller.observe(TopUpFrame(NOW, batteries, False, request))
                self.assertEqual(controller.status, 'Starting top-up')
                self.assertEqual(controller.owned_battery_key, keys[-1])

    def test_top_up_enable_requires_controls_for_the_configured_battery_ids(self):
        self.telemetry.names = {'0': 'Battery 0', '1': 'Battery 1'}
        for bindings in ({'0': CONTROLS}, {'0': CONTROLS, 'other': CONTROLS}):
            with self.subTest(bindings=bindings.keys()):
                self.telemetry.top_up_controls = lambda: bindings
                with self.assertRaisesRegex(HomeAssistantError, 'each configured battery'):
                    self.top_up.enable()
                self.assertFalse(self.top_up.enabled)

    def test_request_expires_at_the_local_off_peak_stop_buffer(self):
        now = NOW.replace(hour=5, minute=59, second=15)
        capacity = replace(
            assessment(Risk.WITHIN_TARGET), quarter=quarter_at(now),
            remaining_allowed_average_w=2500,
            evidence=replace(assessment().evidence, as_of=now),
        )
        policy = ChargingPolicy(timezone(timedelta(hours=1)))
        request = policy.observe(
            ChargeInputs(now, Reading(1900, now), capacity, ChargeActivity(500, None, False, True)),
            target_soc=50,
        )
        end = now + timedelta(seconds=15)
        self.assertEqual((request.target_soc, request.power_w), (50, 500))
        self.assertEqual(request.deadline(now, starting=False), end)
        self.assertIsNone(request.deadline(end, starting=False, confirmed=True))

    def test_controller_uses_target_and_power_from_a_charge_request(self):
        state = frame()
        batteries = tuple(replace(unit, soc=45) for unit in state.batteries)
        end = NOW + timedelta(seconds=10)
        request = ChargeRequest(50, 600, end, end)

        def capture(coro, name):
            coro.close()
            return object()

        self.hass.async_create_background_task = capture
        self.top_up.enabled = True
        self.top_up._value = Mock(return_value='off')
        self.top_up.observe(TopUpFrame(NOW, batteries, False, request))
        self.assertEqual(self.top_up.status, 'Starting top-up')
        self.assertEqual(self.top_up.charge_w, 600)
        self.assertEqual(self.top_up._active_target(), 50)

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
        self.top_up.observe(self.battery_frame(complete))
        self.assertEqual(self.top_up.status, 'All batteries at or above 67%')
        self.assertIsNone(self.top_up._task)

    async def test_lowering_target_stops_an_active_step_without_a_sensor_update(self):
        self.top_up.enabled = True
        self.top_up._owned = '0'
        self.top_up._session_charge_w = 500
        self.top_up._fleet_idle = Mock(return_value=True)
        self.top_up._prepare_charge_limit = AsyncMock(return_value=500)
        self.top_up._wait = AsyncMock()
        self.top_up._write = AsyncMock(return_value=NOW)
        self.top_up._confirmed = Mock(return_value=True)
        self.top_up._power_confirmed = Mock(return_value=True)
        self.top_up._charge_ceiling_is_set = Mock(return_value=True)
        values = {CONTROLS.control: 'on', CONTROLS.mode: 'standby', CONTROLS.power: '500'}
        self.top_up._value = Mock(side_effect=lambda entity, now: values[entity])
        self.top_up._release = AsyncMock()
        task = asyncio.create_task(self.top_up._run('0', 25))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(self.top_up.status, 'Charging')
        self.top_up.configure(500, target_soc=15)  # Battery is already at 20%.
        await asyncio.wait_for(task, timeout=1)
        self.top_up._release.assert_awaited_once_with('0', CONTROLS)
        self.assertIsNone(self.top_up._retry_after)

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
        self.top_up.observe(self.battery_frame(frame()))
        self.assertEqual(self.top_up.status, 'Starting top-up')
        self.assertEqual(self.top_up.charge_w, 500)
        self.top_up.configure(600)
        self.assertEqual(self.top_up.configured_charge_w, 600)
        self.assertEqual(self.top_up.charge_w, 500)

    def test_observed_power_checks_use_session_power(self):
        self.top_up._frame = self.battery_frame(frame(ac=-450))
        self.assertTrue(self.top_up._power_confirmed('0', NOW - timedelta(seconds=1), charging=True))
        self.top_up._frame = self.battery_frame(frame(ac=-600))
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
        self.top_up._frame = self.battery_frame(frame(cap=300))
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
        self.top_up._frame = self.battery_frame(frame(ac=-2400))
        self.assertTrue(self.top_up._power_confirmed('0', NOW - timedelta(seconds=1), charging=True))
        self.top_up._frame = self.battery_frame(frame(ac=-2600))
        with self.assertRaisesRegex(HomeAssistantError, 'exceeded'):
            self.top_up._check_ac_limit('0')

    async def test_adapter_allows_matching_temporary_cap_and_restoration(self):
        unit = replace(UNIT, key='0', max_charge_w=500, capabilities=replace(
            UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
        self.telemetry.battery = lambda key, now: unit if key == unit.key else None
        self.hass.states = SimpleNamespace(get=lambda entity: SimpleNamespace(
            state='off', attributes={}, last_reported=NOW))
        await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                         charge_w=500, value=500)
        await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                         charge_w=500, value=2500, restore_from=500)
        self.assertEqual(self.hass.services.async_call.await_count, 2)
        with self.assertRaises(HomeAssistantError):
            await self.adapter.write_top_up('0', CONTROLS, CONTROLS.charge_limit, 'set_value',
                                             charge_w=500, value=2500, restore_from=800)

    async def test_release_restores_original_limit_using_active_step_power(self):
        self.top_up._owned = '0'
        self.top_up._session_charge_w = 500
        self.top_up.temporary_charge_limit = ('0', 2500, 500)
        self.top_up.configure(600)
        self.top_up._value = Mock(side_effect=lambda entity, now: '500' if entity == CONTROLS.charge_limit else 'off')
        self.top_up._wait = AsyncMock()
        writes = []
        async def write(key, controls, entity, service, **data):
            writes.append((entity, service, data, self.top_up.charge_w))
            return NOW
        self.top_up._write = write
        await self.top_up._release('0', CONTROLS)
        self.assertIn((CONTROLS.charge_limit, 'set_value', {'value': 2500, 'restore_from': 500}, 500), writes)
        self.assertIsNone(self.top_up.temporary_charge_limit)
        self.assertEqual(self.top_up.charge_w, 600)
        self.assertFalse(self.top_up.engaged)

    async def test_same_mode_handover_requires_bound_fresh_idle_standby_telemetry(self):
        unit = replace(UNIT, key='0', ac=Reading(0, NOW))
        self.telemetry.battery = lambda key, now: unit if key == unit.key else None
        work = SimpleNamespace(state=WorkMode.SELF.value, attributes={}, last_reported=NOW)
        force = SimpleNamespace(state='standby', attributes={}, last_reported=NOW)
        self.hass.states = SimpleNamespace(get=lambda entity: {
            'select.work_mode': work, CONTROLS.mode: force,
        }.get(entity))

        async def handover(entity='select.work_mode', controls=CONTROLS):
            await self.adapter.write_top_up('0', controls, entity, 'select_option',
                charge_w=500, handover_context=Context(), option=WorkMode.SELF.value)

        await handover()
        self.assertEqual(self.hass.services.async_call.call_args.args[2],
                         {'entity_id': 'select.work_mode', 'option': WorkMode.SELF.value})
        self.hass.services.async_call.reset_mock()
        for watts in (-500, 500):
            with self.subTest(watts=watts), self.assertRaises(HomeAssistantError):
                unit = replace(unit, ac=Reading(watts, NOW))
                await handover()
        unit = replace(unit, ac=Reading(0, NOW - timedelta(seconds=26)))
        with self.assertRaises(HomeAssistantError):
            await handover()
        unit = replace(unit, ac=Reading(0, NOW), max_discharge_w=100)
        with self.assertRaises(HomeAssistantError):
            await handover()
        unit = replace(unit, max_discharge_w=0)
        force.state = 'charge'
        with self.assertRaises(HomeAssistantError):
            await handover()
        force.state = 'standby'
        for state in (force, work):
            with self.subTest(stale=state.state), self.assertRaises(HomeAssistantError):
                state.last_reported = NOW - timedelta(seconds=26)
                await handover()
            state.last_reported = NOW
        with self.assertRaises(HomeAssistantError):
            await handover(entity='select.other_battery')
        with self.assertRaises(HomeAssistantError):
            await handover(controls=replace(CONTROLS, control='switch.other_battery'))
        unit = replace(unit, mode=WorkMode.TRADE)
        work.state = WorkMode.TRADE.value
        with self.assertRaises(HomeAssistantError):
            await handover()
        self.hass.services.async_call.assert_not_awaited()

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
        values = {CONTROLS.control: 'on', CONTROLS.mode: 'standby', CONTROLS.power: '500'}
        self.top_up._value = Mock(side_effect=lambda entity, now: values[entity])
        self.top_up._release = AsyncMock()
        async def write(*args, **kwargs):
            self.top_up.configure(600)  # Change the setting during this step.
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


class TopUpRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the real controller, adapter and confirmations against device reports."""

    async def asyncSetUp(self):
        self.now = NOW.replace(hour=22)
        self.clock = patch('hems.control.top_up.dt_util.utcnow', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        adapter_clock = patch('hems.control.executor.dt_util.utcnow', side_effect=lambda: self.now)
        adapter_clock.start()
        self.addCleanup(adapter_clock.stop)
        timeout = patch('hems.control.top_up._READ_TIMEOUT', 0.1)
        timeout.start()
        self.addCleanup(timeout.stop)
        self.bindings = {str(i): TopUpControls(f'switch.force_{i}', f'number.power_{i}',
                         f'select.force_{i}', f'number.limit_{i}', f'number.soc_{i}') for i in range(3)}
        self.states = {}
        self.units = {str(i): replace(UNIT, key=str(i), soc=20, max_charge_w=1200,
                      capabilities=replace(UNIT.capabilities, charge_w=NativeRange(0, 2500, 1)))
                      for i in range(3)}
        for key, controls in self.bindings.items():
            for entity, value in ((controls.control, 'off'), (controls.power, '500'),
                                  (controls.mode, 'standby'), (controls.charge_limit, '1200'),
                                  (controls.soc_target, '100'),
                                  (f'select.work_{key}', WorkMode.SELF.value)):
                self.states[entity] = SimpleNamespace(state=value, attributes={}, last_reported=self.now)
            self.states[controls.soc_target].attributes = {'min': 12 if key == '0' else 13,
                                                         'max': 100, 'step': 1,
                                                         'unit_of_measurement': '%'}
        self.writes = []
        self.interrupt_standby = False
        self.failed_stops = 0
        self.optimistic_stop_echo = False
        self.stale_mode = False
        self.stale_ac = False
        self.charging_after_off = False
        self.mode_clears_control = False
        self.native_goals = {}
        self.ignore_target_write = False
        self.risk = Risk.WITHIN_TARGET
        self.grid_w = 200
        self.on_report = None
        self.capacity_meter = None
        self.hass = SimpleNamespace(
            is_stopping=False,
            states=SimpleNamespace(get=self.states.get),
            services=SimpleNamespace(has_service=lambda *args: True,
                                     async_call=AsyncMock(side_effect=self.service)),
            async_create_background_task=lambda coro, name: asyncio.create_task(coro))
        self.telemetry = SimpleNamespace(
            names={'0': 'Office', '1': 'Ground Floor', '2': 'Attic'},
            top_up_controls=lambda: self.bindings,
            control_entity=lambda key, setting: f'select.work_{key}',
            battery=lambda key, now: self.units.get(key))
        self.policy = ChargingPolicy(self.now.tzinfo)
        self.top_up = TopUpController(self.hass, self.telemetry,
                                   MarstekServiceAdapter(self.hass, self.telemetry),
                                   Mock(), charge_w=500, target_soc=50)
        self.top_up.enable()
        self.report()

    async def asyncTearDown(self):
        task = self.top_up._task
        self.top_up.close()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if hasattr(self, 'native'):
            await self.native.async_close()

    def report(self, seconds=0):
        self.now += timedelta(seconds=seconds)
        # Native target mode stops in the device even if HEMS never sends a stop.
        for key, goal in tuple(self.native_goals.items()):
            if self.units[key].soc >= goal:
                self.units[key] = replace(self.units[key], ac=Reading(0, self.now))
                self.states[self.bindings[key].soc_target].state = '13'
                del self.native_goals[key]
        for entity, state in self.states.items():
            if not (self.stale_mode and entity.startswith('select.work_')):
                state.last_reported = self.now
        for key, unit in self.units.items():
            if not self.stale_ac and unit.ac is not None:
                self.units[key] = replace(unit, ac=Reading(unit.ac.value, self.now))
        capacity = assessment(self.risk, predicted=self.grid_w)
        capacity = replace(capacity, quarter=quarter_at(self.now), remaining_allowed_average_w=2500,
                           evidence=replace(capacity.evidence, as_of=self.now))
        if self.capacity_meter is not None:
            capacity = self.capacity_meter()
        self.current = ChargingScenario(self.now, tuple(self.units.values()), Reading(self.grid_w, self.now),
                                  capacity, False)
        if self.on_report is not None:
            self.on_report()
        self.observe(self.current)

    def observe(self, scenario):
        self.top_up.observe(scenario.battery_frame(self.top_up, self.policy))

    async def service(self, domain, service, data, **kwargs):
        self.writes.append((domain, service, dict(data)))
        if domain == 'persistent_notification':
            return
        entity = data['entity_id']
        key = entity.rsplit('_', 1)[1]
        controls = self.bindings[key]
        unit = self.units[key]
        value = data.get('value', data.get('option'))
        if service == 'turn_on':
            value = 'on'
            if self.states[controls.mode].state == 'charge':
                unit = replace(unit, ac=Reading(-500, self.now))
        elif service == 'turn_off':
            value = 'on' if self.failed_stops else 'off'
            if self.failed_stops:
                self.failed_stops -= 1
            elif self.charging_after_off:
                unit = replace(unit, ac=Reading(-500, self.now))
            else:
                unit = replace(unit, ac=Reading(0, self.now))
                self.native_goals.pop(key, None)
        elif entity == controls.mode:
            if value == 'standby' and self.interrupt_standby:
                # The manual command supersedes HEMS's standby before the device reports it.
                self.interrupt_standby = False
                value = 'charge'
            unit = replace(unit, ac=Reading(-500 if value == 'charge' else 0, self.now))
            self.native_goals.pop(key, None)
        elif entity == controls.soc_target:
            if self.ignore_target_write:
                value = self.states[entity].state
            else:
                self.native_goals[key] = value
                self.states[controls.mode].state = 'standby'
                unit = replace(unit, ac=Reading(-500, self.now))
        elif entity == controls.charge_limit:
            unit = replace(unit, max_charge_w=value)
        elif entity == f'number.discharge_{key}':
            unit = replace(unit, max_discharge_w=value, ac=Reading(value, self.now))
        elif entity == f'select.work_{key}':
            unit = replace(unit, mode=WorkMode(value))
            if self.mode_clears_control:
                self.states[controls.control].state = 'off'
        self.states[entity].state = str(value)
        self.units[key] = unit
        # A later physical report, beyond the driver's optimistic service echo.
        if service == 'turn_off' and self.optimistic_stop_echo:
            self.states[entity].state = 'off'
            self.states[entity].last_reported = self.now
            def readback():
                self.states[entity].state = str(value)
                self.report(8)
            asyncio.get_running_loop().call_soon(readback)
        else:
            asyncio.get_running_loop().call_soon(self.report, 8)

    async def charging(self):
        for _ in range(80):
            await asyncio.sleep(0)
            if self.top_up.status == 'Charging':
                return self.top_up._owned
        self.fail(f'No charging step: {self.top_up.status}')

    async def finish_step(self, soc):
        key = self.top_up._owned
        task = self.top_up._task
        self.units[key] = replace(self.units[key], soc=soc)
        self.report()
        await asyncio.wait_for(task, 1)

    async def rollover(self):
        """Use actual counter bracketing and energy budgets across the boundary."""
        await self.charging()
        self.grid_w = 2200  # Includes charging; adding the charge again would fail.
        quarter = quarter_at(self.now)
        engine = CapacityEngine(target_w=2500)
        def meter(at, counter):
            return MeterSnapshot(Reading(self.grid_w, at), counter, None, None, None)
        def counter(at):
            return Reading(1000 + self.grid_w * (at - quarter.start).total_seconds() / 3600, at)
        engine.observe(quarter.start, meter(quarter.start, counter(quarter.start)))
        before = quarter.end - timedelta(seconds=12)
        engine.observe(before, meter(before, counter(before)))
        self.now = quarter.end - timedelta(seconds=1)
        self.counter = counter(self.now)
        self.capacity_meter = lambda: engine.observe(self.now, meter(self.now, self.counter))
        self.report()
        await asyncio.sleep(0)
        self.assertTrue(self.current.has_headroom(self.now, 500, charge_w=500))
        self.report(1)
        self.assertIs(self.current.capacity.risk, Risk.WAITING)
        self.assertIsNone(self.current.capacity.evidence)
        return quarter.end

    async def test_active_step_survives_two_second_meter_rollover(self):
        await self.rollover()
        before = list(self.writes)
        await asyncio.sleep(0)
        self.assertEqual(self.top_up.status, 'Charging')
        self.now += timedelta(seconds=2)
        self.counter = Reading(self.counter.value + self.grid_w * 3 / 3600, self.now)
        self.report()
        await asyncio.sleep(0)
        self.assertIs(self.current.capacity.risk, Risk.WITHIN_TARGET)
        self.assertEqual(self.writes, before)
        self.assertEqual(self.native_goals, {'0': 25})
        self.assertEqual(self.top_up._owned, '0')
        await self.finish_step(25)
        self.assertFalse(self.top_up.engaged)

    async def test_rollover_rejects_insufficient_headroom_and_bad_data(self):
        await self.rollover()
        good = self.current
        previous = self.policy._rollover_from
        bad_frames = {
            'no margin': replace(good, grid=Reading(2400, self.now)),
            'over target': replace(good, grid=Reading(2500, self.now)),
            'missing grid': replace(good, grid=None),
            'stale grid': replace(good, grid=Reading(100, self.now - timedelta(seconds=21))),
            'future grid': replace(good, grid=Reading(100, self.now + timedelta(seconds=1))),
            'stale frame': replace(good, now=self.now - timedelta(seconds=21)),
            'stale meter': replace(good, capacity=replace(good.capacity, risk=Risk.STALE)),
            'conflict': replace(good, capacity=replace(good.capacity, risk=Risk.METER_CONFLICT)),
            'at risk': replace(good, capacity=replace(good.capacity, risk=Risk.AT_RISK)),
            'native busy': replace(good, native_busy=True),
            'changed target': replace(good, capacity=replace(good.capacity, target_w=2450)),
            'stale battery': replace(good, batteries=tuple(
                replace(unit, ac=Reading(unit.ac.value, self.now - timedelta(seconds=26)))
                for unit in good.batteries)),
        }
        for reason, bad in bad_frames.items():
            with self.subTest(reason=reason):
                self.policy._rollover_from = previous
                self.observe(good)
                self.observe(bad)
                self.assertFalse(self.top_up._may_continue('0'))
        self.observe(good)
        self.policy._rollover_from = previous
        self.observe(good)
        self.assertTrue(self.top_up._may_continue('0'))
        # A previous within-target assessment is insufficient if its actual
        # headroom check failed (e.g. the remaining energy budget was too small).
        self.policy._rollover_from = replace(previous, capacity=replace(
            previous.capacity, remaining_allowed_average_w=2200))
        self.observe(good)
        self.assertFalse(self.top_up._may_continue('0'))
        # A previously fresh counter can also expire during the gap.
        self.policy._rollover_from = replace(previous, capacity=replace(
            previous.capacity, evidence=replace(previous.capacity.evidence,
                as_of=self.now - timedelta(seconds=21))))
        self.observe(good)
        self.assertFalse(self.top_up._may_continue('0'))

    async def test_insufficient_rollover_headroom_uses_existing_release(self):
        await self.rollover()
        task = self.top_up._task
        self.grid_w = 2450
        self.report(1)
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].ac.value, 0)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')

    async def test_new_quarter_budget_immediately_ends_rollover_allowance(self):
        await self.rollover()
        task = self.top_up._task
        self.now += timedelta(seconds=2)
        # A large new counter increment consumes headroom despite low live power.
        self.counter = Reading(self.counter.value + 60, self.now)
        self.report()
        self.assertIs(self.current.capacity.risk, Risk.WITHIN_TARGET)
        self.assertLess(self.current.capacity.remaining_allowed_average_w, 2300)
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].ac.value, 0)

    async def test_rollover_allowance_cannot_reopen_after_new_quarter_evidence(self):
        await self.rollover()
        waiting = self.current
        self.now += timedelta(seconds=2)
        self.counter = Reading(self.counter.value + self.grid_w * 3 / 3600, self.now)
        self.report()
        self.assertTrue(self.top_up._may_continue('0'))
        self.assertIsNotNone(self.current.capacity.evidence)
        self.observe(replace(self.current, capacity=replace(
            waiting.capacity, elapsed_s=2, remaining_s=898)))
        self.assertFalse(self.top_up._may_continue('0'))

    async def test_rollover_deadline_is_not_extended_by_more_waiting_reports(self):
        boundary = await self.rollover()
        self.report(2)
        await asyncio.sleep(0)
        self.assertTrue(self.top_up._may_continue('0'))
        self.report(2)
        await asyncio.sleep(0)
        self.assertTrue(self.top_up._may_continue('0'))
        task = self.top_up._task
        self.report(1)
        self.assertEqual(self.now, boundary + timedelta(seconds=5))
        self.assertFalse(self.top_up._may_continue('0'))
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)

    async def test_rollover_times_out_without_another_meter_event(self):
        await self.rollover()
        # Enter late in the fixed five-second window; keep a real advancing
        # clock while emitting no further reports until the stop command.
        self.report(4.95)
        task = self.top_up._task
        started = asyncio.get_running_loop().time()
        def clock():
            return self.now + timedelta(seconds=asyncio.get_running_loop().time() - started)
        with patch('hems.control.top_up.dt_util.utcnow', side_effect=clock):
            await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertEqual(self.units['0'].ac.value, 0)

    async def test_new_charge_is_blocked_during_rollover_gap(self):
        await self.rollover()
        before = list(self.writes)
        self.assertFalse(self.current.has_headroom(self.now, charge_w=500))
        self.assertFalse(self.top_up._may_continue())
        self.top_up._charging_confirmed = False
        self.assertFalse(self.top_up._may_continue('0'))
        self.top_up._charging_confirmed = True
        # Exercise admission with an idle fleet and no owned step as well.
        idle = replace(self.current, batteries=tuple(replace(unit, ac=Reading(0, self.now))
                                                   for unit in self.current.batteries))
        other = TopUpController(self.hass, self.telemetry, self.top_up._adapter,
                            Mock(), charge_w=500)
        other.enable()
        other._value = Mock(return_value='off')
        policy = ChargingPolicy(self.now.tzinfo)
        other.observe(idle.battery_frame(other, policy))
        self.assertIsNone(other._task)
        self.assertEqual(other.status, AWAITING_CHARGE_REQUEST)
        self.assertEqual(policy.waiting_reason, 'Waiting for grid headroom')
        self.assertEqual(self.writes, before)

    async def test_manual_charge_and_failed_stop_recover_then_all_three_reach_target(self):
        self.assertEqual(await self.charging(), '0')
        self.native_goals.clear()  # An interrupted stop needs the standby path.
        self.interrupt_standby = True
        self.failed_stops = 2  # Reject both direct Off and fallback Off.
        await self.finish_step(25)
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')
        self.assertEqual(self.states[self.bindings['0'].control].state, 'on')
        self.assertEqual(self.states[self.bindings['0'].mode].state, 'standby')
        self.report(29)
        self.assertIsNone(self.top_up._task)  # No handoff while Office is uncertain.
        self.report(1)
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertIsNone(self.top_up._retry_after)
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.report(30)
        self.assertEqual(await self.charging(), '1')  # Lowest battery after recovery.
        for _ in range(17):
            key = await self.charging()
            await self.finish_step(min(50, self.units[key].soc + 5))
            self.report(30)
        self.assertEqual([unit.soc for unit in self.units.values()], [50, 50, 50])
        self.assertEqual(self.top_up.status, 'All batteries at or above 50%')
        self.assertTrue(all(state.state == 'off' for entity, state in self.states.items()
                            if entity.startswith('switch.')))
        self.assertTrue(all(unit.max_charge_w == 1200 for unit in self.units.values()))

    async def test_disabled_top_up_still_retries_release_and_restores_its_limit(self):
        await self.charging()
        self.failed_stops = 2
        task = self.top_up._task
        self.top_up.disable()
        await asyncio.wait_for(task, 1)
        self.assertTrue(self.top_up.engaged)
        self.assertEqual(self.top_up.temporary_charge_limit, ('0', 1200, 500))
        # A successful manual RS485-off does not discard the pending cap restoration.
        self.states[self.bindings['0'].control].state = 'off'
        self.report(30)
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.top_up.status, 'Off')
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.report(3600)
        self.assertIsNone(self.top_up._task)

    async def test_repeated_failures_back_off_alert_once_and_dismiss_after_recovery(self):
        await self.charging()
        self.failed_stops = 10  # Two Off attempts per failed release.
        await self.finish_step(25)
        for failures, delay in enumerate((30, 60, 120, 300, 300), start=1):
            self.assertEqual(self.top_up._retry_after - self.now, timedelta(seconds=delay))
            self.assertEqual(sum(domain == 'persistent_notification' and service == 'create'
                                 for domain, service, _ in self.writes), int(failures >= 3))
            self.report(delay - 1)
            self.assertIsNone(self.top_up._task)
            self.report(1)
            await asyncio.wait_for(self.top_up._task, 1)
        alerts = [data for domain, service, data in self.writes
                  if domain == 'persistent_notification' and service == 'create']
        self.assertEqual(len(alerts), 1)
        self.assertIn('Office', alerts[0]['message'])
        self.assertTrue(any(domain == 'persistent_notification' and service == 'dismiss'
                            for domain, service, _ in self.writes))
        self.assertFalse(self.top_up.engaged)

    async def test_newer_manual_charge_limit_is_preserved_and_reported(self):
        await self.charging()
        self.states[self.bindings['0'].charge_limit].state = '650'
        self.units['0'] = replace(self.units['0'], max_charge_w=650)
        await self.finish_step(25)
        self.assertEqual(self.units['0'].max_charge_w, 650)
        self.assertIsNone(self.top_up.temporary_charge_limit)
        self.assertFalse(self.top_up.engaged)
        self.assertTrue(any(domain == 'persistent_notification' and 'preserved' in data.get('message', '')
                            for domain, _, data in self.writes))
        self.report(30)
        self.assertEqual(await self.charging(), '1')

    async def test_stale_normal_mode_readback_cannot_authorize_handoff(self):
        await self.charging()
        self.stale_mode = True
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')

    async def test_release_recovers_an_interrupted_manual_handover(self):
        await self.charging()
        self.mode_clears_control = True
        self.units['0'] = replace(self.units['0'], mode=WorkMode.MANUAL, ac=Reading(0, self.now))
        self.states['select.work_0'].state = WorkMode.MANUAL.value
        self.states[self.bindings['0'].mode].state = 'standby'
        self.states[self.bindings['0'].control].state = 'off'
        await self.finish_step(25)
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.assertFalse(self.top_up.engaged)
        self.assertIsNone(self.top_up._mode_handover)

    async def test_completed_step_releases_directly_without_manual_or_standby(self):
        await self.charging()
        self.writes.clear()
        await self.finish_step(25)
        commands = [(data['entity_id'], data.get('option', service))
                    for domain, service, data in self.writes if domain in {'select', 'switch'}]
        self.assertEqual(commands, [
            (self.bindings['0'].control, 'turn_off'),
        ])
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.report(30)
        self.assertEqual(await self.charging(), '1')

    async def test_rejected_direct_off_falls_back_to_explicit_self_consumption(self):
        await self.charging()
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.failed_stops = 1
        self.optimistic_stop_echo = True
        self.writes.clear()
        await self.finish_step(25)
        commands = [(data['entity_id'], data.get('option', service))
                    for domain, service, data in self.writes if domain in {'select', 'switch'}]
        self.assertEqual(commands, [
            (self.bindings['0'].control, 'turn_off'),
            (self.bindings['0'].mode, 'standby'),
            ('select.work_0', WorkMode.SELF.value),
            (self.bindings['0'].control, 'turn_off'),
        ])
        self.assertFalse(any(data.get('option') == WorkMode.MANUAL.value
                             for _, _, data in self.writes))
        self.assertFalse(self.top_up.engaged)
        self.assertIsNone(self.top_up._retry_after)
        self.assertIsNone(self.top_up.temporary_charge_limit)
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.assertEqual(self.units['0'].ac.value, 0)
        self.report(30)
        self.assertEqual(await self.charging(), '1')

    async def test_rejected_fallback_off_retains_ownership_and_limit_until_retry(self):
        await self.charging()
        self.failed_stops = 2
        self.optimistic_stop_echo = True
        self.writes.clear()
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'on')
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')
        self.assertEqual(self.top_up.temporary_charge_limit, ('0', 1200, 500))
        self.assertEqual(self.units['0'].max_charge_w, 500)
        self.assertIsNone(self.top_up._mode_handover)
        self.assertEqual([data.get('option') for domain, _, data in self.writes if domain == 'select'],
                         ['standby', WorkMode.SELF.value])
        self.report(29)
        self.assertIsNone(self.top_up._task)
        self.assertTrue(all(self.states[self.bindings[key].control].state == 'off'
                            for key in ('1', '2')))
        self.report(1)
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.assertFalse(any(data.get('option') == WorkMode.MANUAL.value
                             for _, _, data in self.writes))

    async def test_immediate_off_echo_without_device_report_cannot_release(self):
        await self.charging()
        original = self.service
        async def service(domain, service, data, **kwargs):
            if service != 'turn_off':
                await original(domain, service, data, **kwargs)
                return
            self.writes.append((domain, service, dict(data)))
            # Only HA's optimistic update: there is no later physical report.
            state = self.states[data['entity_id']]
            state.state = 'off'
            state.last_reported = self.now
        self.hass.services.async_call.side_effect = service
        self.writes.clear()
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')
        self.assertEqual(self.units['0'].max_charge_w, 500)
        self.assertEqual(self.top_up.temporary_charge_limit, ('0', 1200, 500))
        self.assertEqual(sum(service == 'turn_off' for _, service, _ in self.writes), 2)
        self.assertFalse(any(data.get('option') == WorkMode.MANUAL.value
                             for _, _, data in self.writes))

    async def test_fresh_off_with_discharging_ac_is_not_an_idle_release(self):
        await self.charging()
        original = self.service
        async def service(domain, service, data, **kwargs):
            await original(domain, service, data, **kwargs)
            if service == 'turn_off':
                self.units['0'] = replace(self.units['0'], ac=Reading(200, self.now))
        self.hass.services.async_call.side_effect = service
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.units['0'].max_charge_w, 500)

    async def test_adapter_refuses_manual_even_with_handover_context(self):
        await self.charging()
        self.units['0'] = replace(self.units['0'], ac=Reading(0, self.now))
        before = list(self.writes)
        with self.assertRaises(HomeAssistantError):
            await self.top_up._adapter.write_top_up('0', self.bindings['0'],
                'select.work_0', 'select_option', charge_w=500,
                handover_context=Context(), option=WorkMode.MANUAL.value)
        self.assertEqual(self.writes, before)

    async def test_stale_stopped_power_cannot_authorize_completed_handoff(self):
        await self.charging()
        self.stale_ac = True
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.units['0'].max_charge_w, 500)

    async def test_enable_toggle_does_not_bypass_pending_release_backoff(self):
        await self.charging()
        self.failed_stops = 2
        await self.finish_step(25)
        retry_after = self.top_up._retry_after
        self.top_up.disable()
        self.top_up.enable()
        self.report()
        self.assertEqual(self.top_up._retry_after, retry_after)
        self.assertIsNone(self.top_up._task)
        self.assertTrue(self.top_up.engaged)

    async def test_alert_delivery_failure_does_not_interrupt_recovery(self):
        await self.charging()
        self.failed_stops = 6
        original = self.service
        async def service(domain, *args, **kwargs):
            if domain == 'persistent_notification':
                raise HomeAssistantError('Notification service unavailable')
            await original(domain, *args, **kwargs)
        self.hass.services.async_call.side_effect = service
        await self.finish_step(25)
        for delay in (30, 60, 120):
            self.report(delay)
            await asyncio.wait_for(self.top_up._task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].max_charge_w, 1200)

    async def test_charging_power_despite_rs485_off_cannot_authorize_handoff(self):
        await self.charging()
        self.writes.clear()
        self.charging_after_off = True
        await self.finish_step(25)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.assertEqual(self.units['0'].ac.value, -500)
        self.assertEqual(self.units['0'].mode, WorkMode.SELF)
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')
        self.assertEqual(self.top_up.temporary_charge_limit, ('0', 1200, 500))
        self.assertEqual(self.units['0'].max_charge_w, 500)
        self.assertEqual(self.writes, [('switch', 'turn_off',
                                      {'entity_id': self.bindings['0'].control})])
        self.report(29)
        self.assertIsNone(self.top_up._task)
        self.assertTrue(all(self.states[self.bindings[key].control].state == 'off'
                            for key in ('1', '2')))
        self.charging_after_off = False
        self.report(1)
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].max_charge_w, 1200)
        self.report(30)
        self.assertEqual(await self.charging(), '1')

    async def test_charging_resumes_during_limit_restoration_retains_ownership(self):
        await self.charging()
        original = self.service
        async def service(domain, service, data, **kwargs):
            await original(domain, service, data, **kwargs)
            if data.get('entity_id') == self.bindings['0'].charge_limit:
                self.units['0'] = replace(self.units['0'], ac=Reading(-500, self.now))
        self.hass.services.async_call.side_effect = service
        await self.finish_step(25)
        self.assertTrue(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertEqual(self.top_up._owned, '0')
        self.assertIsNotNone(self.top_up.temporary_charge_limit)

    async def test_saved_enable_recovers_existing_override_outside_off_peak_hours(self):
        self.top_up.close()
        task = self.top_up._task
        await asyncio.gather(task, return_exceptions=True)
        self.now = self.now.replace(hour=12)
        self.states[self.bindings['0'].control].state = 'on'
        self.states[self.bindings['0'].mode].state = 'charge'
        self.units['0'] = replace(self.units['0'], ac=Reading(-500, self.now))
        self.top_up = TopUpController(self.hass, self.telemetry,
                                   MarstekServiceAdapter(self.hass, self.telemetry),
                                   Mock())
        self.top_up.enable()
        self.report()
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertEqual(self.states[self.bindings['0'].control].state, 'off')
        self.report(30)
        self.assertEqual(self.top_up.status, AWAITING_CHARGE_REQUEST)
        self.assertEqual(self.policy.waiting_reason, 'Waiting for off-peak hours')
        self.assertIsNone(self.top_up._task)

    async def test_native_target_is_the_last_start_command_and_is_not_rewritten_while_charging(self):
        await self.charging()
        self.assertEqual(self.top_up.native_target_soc, 25)
        self.assertEqual(self.native_goals, {'0': 25})
        self.assertEqual(self.writes[-1][2], {'entity_id': self.bindings['0'].soc_target, 'value': 25})
        before = list(self.writes)
        for _ in range(3):
            self.report(5)
            await asyncio.sleep(0)
        self.assertEqual(self.writes, before)
        self.assertFalse(any(data.get('option') == 'charge' for _, _, data in self.writes))
        self.units['0'] = replace(self.units['0'], soc=25)
        task = self.top_up._task
        self.report()
        # Native battery logic acts synchronously before HEMS gets an event-loop turn.
        self.assertEqual(self.units['0'].ac.value, 0)
        self.assertEqual(self.writes, before)
        await asyncio.wait_for(task, 1)
        self.assertIsNone(self.top_up.native_target_soc)

    async def test_hems_waits_for_native_stop_before_handover(self):
        await self.charging()
        self.native_goals.clear()  # Model a battery whose physical stop is delayed.
        before = list(self.writes)
        self.units['0'] = replace(self.units['0'], soc=25)
        self.report()
        await asyncio.sleep(0)
        self.assertEqual(self.writes, before)
        self.assertEqual(self.top_up.status, 'Charging')
        task = self.top_up._task
        self.units['0'] = replace(self.units['0'], ac=Reading(0, self.now))
        self.report(2)
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertIsNone(self.top_up._retry_after)

    async def test_watchdog_stops_a_battery_that_does_not_stop_at_native_target(self):
        await self.charging()
        self.native_goals.clear()
        await self.finish_step(25)
        self.assertEqual(self.units['0'].ac.value, 0)
        self.assertFalse(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertIn('retrying', self.top_up.status)

    async def test_unconfirmed_target_never_falls_back_to_unbounded_force_charge(self):
        await self.charging()
        await self.finish_step(25)
        self.ignore_target_write = True
        self.writes.clear()
        self.report(30)
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertFalse(self.top_up.engaged)
        self.assertFalse(any(data.get('option') == 'charge' for _, _, data in self.writes))
        self.assertEqual(self.states[self.bindings['1'].control].state, 'off')

    async def test_missing_target_entity_blocks_start_but_does_not_block_recovery(self):
        await self.charging()
        await self.finish_step(25)
        self.bindings['1'] = replace(self.bindings['1'], soc_target=None)
        self.writes.clear()
        self.report(30)
        self.assertIn('enable it', self.top_up.status)
        self.assertIsNone(self.top_up._task)
        self.assertEqual(self.writes, [])
        self.states[self.bindings['1'].control].state = 'on'
        self.report()
        await asyncio.wait_for(self.top_up._task, 1)
        self.assertEqual(self.states[self.bindings['1'].control].state, 'off')

    async def test_target_below_native_minimum_is_not_rounded_above_requested_step(self):
        await self.charging()
        await self.finish_step(25)
        self.states[self.bindings['1'].soc_target].attributes['min'] = 30
        self.writes.clear()
        self.report(30)
        self.assertIn('outside', self.top_up.status)
        self.assertEqual(self.writes, [])

    async def test_lowering_target_releases_a_higher_native_goal_even_when_soc_is_below_new_target(self):
        await self.charging()
        task = self.top_up._task
        self.top_up.configure(500, target_soc=22)  # Current SOC 20, armed goal 25.
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertNotIn('0', self.native_goals)
        self.assertEqual(self.units['0'].ac.value, 0)

    async def test_manual_target_change_triggers_recovery_without_reasserting_old_goal(self):
        await self.charging()
        self.states[self.bindings['0'].soc_target].state = '100'
        self.native_goals['0'] = 100
        self.writes.clear()
        task = self.top_up._task
        self.report()
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertIsNotNone(self.top_up._retry_after)
        self.assertFalse(any(data.get('entity_id') == self.bindings['0'].soc_target
                             for _, _, data in self.writes))

    async def test_adapter_refuses_native_commands_that_could_discharge_or_exceed_the_cap(self):
        await self.charging()
        controls = self.bindings['0']
        for goal, watts in ((10, 500), (20, 500), (25, 300)):
            with self.subTest(goal=goal, watts=watts), self.assertRaises(HomeAssistantError):
                await self.top_up._adapter.write_top_up('0', controls, controls.soc_target,
                    'set_value', charge_w=watts, goal_soc=goal, value=goal)
        with self.assertRaises(HomeAssistantError):
            await self.top_up._adapter.write_top_up('0', controls, controls.mode,
                'select_option', charge_w=500, option='charge')

    async def test_disabling_soc_entity_during_charging_still_allows_safe_release(self):
        await self.charging()
        controls = self.bindings['0']
        self.bindings['0'] = replace(controls, soc_target=None)
        self.states[controls.soc_target].state = 'unavailable'
        task = self.top_up._task
        self.report()
        await asyncio.wait_for(task, 1)
        self.assertFalse(self.top_up.engaged)
        self.assertEqual(self.units['0'].ac.value, 0)
        with self.assertRaises(HomeAssistantError):
            await self.top_up._adapter.write_top_up('0', controls, controls.soc_target,
                'set_value', charge_w=500, goal_soc=25, value=25)

    async def test_rejected_discharge_leaves_off_peak_top_up_free_to_charge(self):
        await self.charging()
        await self.finish_step(25)

        command = DischargeCommand('0', 500, peak=True)
        adapter = Mock(discharge_entity=Mock(return_value='number.discharge_0'),
                       read_battery=Mock(return_value=self.units['0']),
                       read_discharge=Mock(return_value=Reading(0, self.now)),
                       write_discharge=AsyncMock())
        self.native = NativeExecutor(self.hass, adapter, Mock(return_value=True), Mock())
        self.now += timedelta(seconds=31)
        with patch.object(self.hass, 'async_create_background_task', lambda coro, name: asyncio.Task(
            coro, loop=asyncio.get_running_loop(), name=name, eager_start=True,
        )):
            self.native.schedule(self.now, command, 0)
            await self.native._task
        adapter.write_discharge.assert_not_awaited()

        def include_executor_activity():
            self.current = replace(self.current, native_busy=self.native.busy)

        self.on_report = include_executor_activity
        self.report()
        self.assertEqual(await self.charging(), '1')

    async def capacity_dispatch_with_unavailable_peer(self, risk, *, offline=False):
        """Use the real planner, safety gate, executor, adapter and top-up controller."""
        await self.charging()
        if offline:
            await self.finish_step(25)
            self.top_up.disable()
            blocked = '1'
            self.units[blocked] = replace(self.units[blocked], soc=None, ac=None, mode=None,
                                          max_charge_w=None, max_discharge_w=None)
        else:
            blocked = self.top_up.owned_battery_key
            self.failed_stops = 100  # Keep both direct and fallback release stuck.
            task = self.top_up._task
            self.risk = risk
            self.grid_w = 3480
            self.report()
            await asyncio.wait_for(task, 1)
            self.assertTrue(self.top_up.engaged)
            self.assertIsNotNone(self.top_up._retry_after)
        self.risk = risk
        self.grid_w = 3480
        self.report()
        self.pipeline = DischargeHarness(local_tz=self.now.tzinfo, options=lambda: {}, battery_keys=self.units)
        self.telemetry.control_entity = lambda key, setting: (
            f'number.discharge_{key}' if setting == Setting.DISCHARGE_W else f'select.work_{key}')
        self.telemetry.discharge_readback = lambda key, now: Reading(
            float(self.states[f'number.discharge_{key}'].state),
            self.states[f'number.discharge_{key}'].last_reported)
        for key in self.units:
            self.states[f'number.discharge_{key}'] = SimpleNamespace(
                state='0', attributes={}, last_reported=self.now)

        def live_frame(now):
            return self.pipeline.frame(now=now, capacity=self.current.capacity,
                grid=self.current.grid, counter=Reading(1000, now), fleet=tuple(self.units.values()),
                executor=self.native)

        fleet = self.pipeline.fleet
        fleet._adapter = self.top_up._adapter
        fleet._top_up = self.top_up
        self.native = NativeExecutor(
            self.hass, self.top_up._adapter, fleet._authorize_discharge, fleet._discharge_finished,
        )
        fleet._native = self.native
        fleet._recheck_discharge = lambda now, power: (live_frame(now).request(power, {}), DischargeLimits())
        fleet._read_fleet = lambda now: fleet._fleet_snapshot(now, tuple(self.units.values()))
        for key in self.units:
            if offline and key == blocked:
                continue
            fleet._arm(key)

        live = None

        def evaluate():
            nonlocal live
            live = self.pipeline.observe(live_frame(self.now), fleet, self.top_up)
            self.current = replace(self.current, native_busy=self.native.busy)

        self.on_report = evaluate
        self.writes.clear()
        expected = set(self.units) - {blocked}
        for _ in range(5):
            self.report(30)
            if self.native._task is not None:
                await asyncio.wait_for(self.native._task, 2)
            if expected <= fleet._owned_support:
                break
        self.assertEqual(live.plan.strategy, Strategy.CAPACITY)
        self.assertEqual(fleet._owned_support, expected)
        commands = [data for _, service, data in self.writes if service == 'set_value'
                    and data['entity_id'].startswith('number.discharge_')]
        self.assertEqual({data['entity_id'] for data in commands},
                         {f'number.discharge_{key}' for key in expected})
        self.assertTrue(all(0 < data['value'] <= 800 for data in commands))
        self.assertLessEqual(sum(self.units[key].max_discharge_w for key in expected), 1600)
        self.assertTrue(all(self.units[key].ac.value > 0 for key in expected))
        if not offline:
            self.assertTrue(self.top_up.engaged)
            self.assertEqual(self.top_up.owned_battery_key, blocked)
            self.assertEqual(self.units[blocked].max_discharge_w, 0)
            self.assertIsNotNone(self.top_up.temporary_charge_limit)

    async def test_capacity_dispatches_to_other_batteries_during_stuck_release_at_risk(self):
        await self.capacity_dispatch_with_unavailable_peer(Risk.AT_RISK)

    async def test_capacity_dispatches_to_other_batteries_during_stuck_release_when_unavoidable(self):
        await self.capacity_dispatch_with_unavailable_peer(Risk.UNAVOIDABLE)

    async def test_capacity_dispatches_to_both_healthy_batteries_when_one_is_offline(self):
        await self.capacity_dispatch_with_unavailable_peer(Risk.AT_RISK, offline=True)


if __name__ == '__main__':
    unittest.main()
