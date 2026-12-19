"""Verify that the primary strategy entity exposes real control decisions."""

import support  # noqa: F401
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import patch

from ha_boundaries import home_assistant_boundaries
from test_pipelines import UNIT
from hems.models.battery import DischargeCommand
from hems.models.state import LiveControlResult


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
    def test_battery_management_keeps_requested_and_confirmed_limits_separate(self):
        sensor = load_sensor()
        description = next(d for d in sensor.SENSORS if d.key == 'battery_management')
        manager = SimpleNamespace(discharge_request=DischargeCommand('battery', 0),
                                  last_confirmed_w={'battery': 250}, unit_status=lambda key: 'Managed by HEMS',
                                  capacity_status='Available')
        coordinator = SimpleNamespace(battery_control=manager, data=SimpleNamespace(fleet=(UNIT,)),
                                      telemetry=SimpleNamespace(marstek=SimpleNamespace(names={'battery': 'Battery'})))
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
        manager = SimpleNamespace(battery_strategy_state='inactive', battery_control_status='Off')
        coordinator = SimpleNamespace(battery_control=manager,
            data=SimpleNamespace(live=LiveControlResult(), fleet=(), native_setting_changes=()),
            top_up=SimpleNamespace(status='Off'), telemetry=SimpleNamespace(marstek=SimpleNamespace(names={})))
        entity = sensor.HemsSensor(SimpleNamespace(entry_id='office', runtime_data=coordinator), description)
        self.assertEqual(entity._attr_unique_id, 'office_live_battery_strategy')
        for decision in ('preserve', 'solar', 'self_consumption', 'capacity', 'inactive', 'top_up'):
            manager.battery_strategy_state = decision
            self.assertEqual(entity.native_value, decision)
            self.assertIn(decision, description.options)
        attributes = entity.extra_state_attributes
        self.assertEqual(attributes['planned_targets'], [])
        self.assertEqual(attributes['decision_reason'], 'Off')
