"""Verify that the primary strategy entity exposes real control decisions."""

import support  # noqa: F401
from dataclasses import dataclass, replace
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import UNIT
from hems.models.battery import BatteryPlan, DischargeCommand, FleetStatus, LiveControlResult, Strategy
from hems.models.readings import Reading


def load_sensor():
    with home_assistant_boundaries() as modules:
        @dataclass(frozen=True, kw_only=True)
        class Description:
            key: str
            translation_key: str
            device_class: str | None = None
            options: list | None = None
            native_unit_of_measurement: str | None = None
            state_class: str | None = None
            suggested_display_precision: int | None = None
            entity_category: str | None = None
            entity_registry_enabled_default: bool = True

        class Entity:
            def __init__(self, coordinator):
                self.coordinator = coordinator

            @classmethod
            def __class_getitem__(cls, key):
                return cls

        sensor = ModuleType('homeassistant.components.sensor')
        sensor.SensorEntityDescription = Description
        sensor.SensorEntity = type('SensorEntity', (), {})
        sensor.SensorDeviceClass = SimpleNamespace(POWER='power', ENERGY='energy',
            ENUM='enum', BATTERY='battery', TIMESTAMP='timestamp', DURATION='duration')
        sensor.SensorStateClass = SimpleNamespace(MEASUREMENT='measurement')
        modules['homeassistant.helpers.update_coordinator'].CoordinatorEntity = Entity
        modules['homeassistant.helpers.device_registry'].DeviceEntryType = SimpleNamespace(SERVICE='service')
        modules['homeassistant.helpers.device_registry'].DeviceInfo = lambda **kwargs: kwargs
        for key, value in dict(EntityCategory=SimpleNamespace(DIAGNOSTIC='diagnostic'),
                              UnitOfEnergy=SimpleNamespace(WATT_HOUR='Wh'),
                              UnitOfPower=SimpleNamespace(WATT='W'),
                              UnitOfTime=SimpleNamespace(SECONDS='s')).items():
            setattr(modules['homeassistant.const'], key, value)
        platform = ModuleType('homeassistant.helpers.entity_platform')
        platform.AddConfigEntryEntitiesCallback = object
        import hems
        with patch.object(hems, 'HemsConfigEntry', object, create=True), patch.dict(sys.modules, {
            'homeassistant.components': ModuleType('homeassistant.components'),
            'homeassistant.components.sensor': sensor,
            'homeassistant.helpers.entity_platform': platform,
        }):
            from hems import sensor as result
        return result


class SensorTests(unittest.TestCase):
    def test_fleet_totals_use_the_configured_batteries(self):
        sensor = load_sensor()
        metrics = {entry.key: entry.value for entry in sensor.SENSORS}
        sample = tuple(
            replace(UNIT, key=str(i), soc=20 + 10 * i, ac=Reading(100 * (i - 1), UNIT.ac.reported_at))
            for i in range(5)
        )
        for size, charge, discharge, soc in (
            (0, None, None, None), (1, 100, 0, 20), (2, 100, 0, 25), (5, 100, 600, 40),
        ):
            with self.subTest(size=size):
                state = SimpleNamespace(fleet=sample[:size])
                self.assertEqual(metrics['fleet_charge'](state), charge)
                self.assertEqual(metrics['fleet_discharge'](state), discharge)
                self.assertEqual(metrics['fleet_soc'](state), soc)

        state = SimpleNamespace(fleet=(sample[0], replace(sample[1], ac=None, soc=None)))
        for metric in ('fleet_charge', 'fleet_discharge', 'fleet_soc'):
            self.assertIsNone(metrics[metric](state))

    def test_battery_management_keeps_requested_and_confirmed_limits_separate(self):
        sensor = load_sensor()
        description = next(d for d in sensor.SENSORS if d.key == 'battery_management')
        manager = SimpleNamespace(
            discharge_request=DischargeCommand('battery', 0),
            last_confirmed_w={'battery': 250},
            status=lambda: SimpleNamespace(armed={'battery'}, batteries=(UNIT,)),
            names={'battery': 'Battery'},
        )
        coordinator = SimpleNamespace(
            fleet=manager, data=SimpleNamespace(fleet=(UNIT,)), capacity_status='Available',
        )
        entity = sensor.HemsSensor(SimpleNamespace(entry_id='office', runtime_data=coordinator), description)
        battery = entity.extra_state_attributes['batteries'][0]
        self.assertIsNone(battery['reported_limit_w'])
        self.assertEqual(battery['requested_limit_w'], 0)
        self.assertEqual(battery['last_confirmed_limit_w'], 250)

    def test_primary_strategy_uses_controller_including_top_up_and_inactive_states(self):
        sensor = load_sensor()
        description = next(d for d in sensor.SENSORS if d.key == 'battery_strategy')
        self.assertTrue(description.entity_registry_enabled_default)
        self.assertIsNone(description.entity_category)
        state = FleetStatus(
            configured=True, waiting_for_readbacks=False, write_pending=False,
            armed=frozenset(), owned_support=frozenset(), top_up_enabled=False, top_up_engaged=False,
            top_up_status='Off', plan=None, batteries=(),
        )
        manager = SimpleNamespace(status=lambda: state, names={})
        coordinator = SimpleNamespace(
            fleet=manager, top_up_status='Waiting for grid headroom', battery_control_status='Charging',
            data=SimpleNamespace(live=LiveControlResult(), fleet=(), native_setting_changes=()),
        )
        entity = sensor.HemsSensor(SimpleNamespace(entry_id='office', runtime_data=coordinator), description)
        self.assertEqual(entity._attr_unique_id, 'office_live_battery_strategy')
        self.assertEqual(entity.native_value, 'inactive')
        for strategy in (Strategy.PRESERVE, Strategy.SOLAR, Strategy.SELF_CONSUMPTION, Strategy.CAPACITY):
            state = replace(state, armed=frozenset({'battery'}), plan=BatteryPlan(strategy))
            self.assertEqual(entity.native_value, strategy.value)
            self.assertIn(strategy.value, description.options)
        state = replace(state, top_up_enabled=True, top_up_engaged=True, top_up_status='Charging')
        self.assertEqual(entity.native_value, 'top_up')
        attributes = entity.extra_state_attributes
        self.assertEqual(attributes['planned_targets'], [])
        self.assertEqual(attributes['decision_reason'], 'Charging')
        self.assertEqual(attributes['top_up_status'], 'Waiting for grid headroom')
