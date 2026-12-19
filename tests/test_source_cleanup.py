"""Upgrade cleanup preserves current bindings and other integrations' entities."""

import support  # noqa: F401
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ha_boundaries import home_assistant_boundaries

with home_assistant_boundaries():
    from hems.telemetry.cleanup import remove_retired_sources


class SourceCleanupTests(unittest.TestCase):
    def test_removes_retired_options_and_only_hems_owned_entity(self):
        kept = {"capacity_target_w": 2500, "battery_devices": ["battery"],
                "load_sources": {"washer_power": "sensor.washer"},
                "peak_soc_reserve": 30, "emergency_soc_reserve": 15,
                "top_up_target_soc": 50, "automatic_management": True, "off_peak_top_up": True}
        limits = {"site_w": 1200, "unit_w": {"battery": 600}, "minimum_soc": {"battery": 15}}
        entry = SimpleNamespace(entry_id="controller", options={
            **kept, "ev_power": "sensor.car_power", "ev_status": "sensor.car_status",
            "winter_profile": {"reserve_1": 70}, "winter_preservation": False,
            "discharge_threshold_w": 1000, "discharge_hysteresis_w": 50, "solar_soc_target": 80,
            "native_permits": {
                "battery": {"owner_capacity": True, "unit_discharge_w": 600.0,
                            "site_discharge_w": 1200, "floor_pct": 15},
                "other": {"unit_discharge_w": 0, "site_discharge_w": 1800, "floor_pct": False},
            },
        })
        old_options = entry.options
        def update(config_entry, *, options):
            config_entry.options = options
        hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=Mock(side_effect=update)))
        entities = {
            row.entity_id: row for row in (
                SimpleNamespace(entity_id="sensor.hems_car", config_entry_id="controller",
                                platform="hems", domain="sensor", unique_id="controller_ev_power"),
                SimpleNamespace(entity_id="sensor.car_power", config_entry_id="source",
                                platform="ohme", domain="sensor", unique_id="car_power"),
                SimpleNamespace(entity_id="sensor.hems_grid", config_entry_id="controller",
                                platform="hems", domain="sensor", unique_id="controller_grid_power"),
                SimpleNamespace(entity_id="sensor.other", config_entry_id="another_controller",
                                platform="hems", domain="sensor", unique_id="another_controller_ev_power"),
            )
        }
        for domain, key in (('switch', 'winter_preservation'),
                            ('number', 'discharge_threshold_w'), ('number', 'discharge_hysteresis_w'),
                            ('number', 'solar_soc_target'), ('switch', 'native_battery_charge'),
                            ('switch', 'native_battery_capacity'), ('button', 'native_reconcile_battery'),
                            ('button', 'stop_hems')):
            entity_id = f'{domain}.{key}'
            entities[entity_id] = SimpleNamespace(entity_id=entity_id, config_entry_id='controller',
                                                  platform='hems', domain=domain,
                                                  unique_id=f'controller_{key}')
        entities['number.peak_reserve'] = SimpleNamespace(
            entity_id='number.peak_reserve', config_entry_id='controller', platform='hems',
            domain='number', unique_id='controller_peak_soc_reserve')
        registry = SimpleNamespace(async_remove=Mock(side_effect=entities.pop))
        def entries(registry, entry_id):
            return [row for row in entities.values() if row.config_entry_id == entry_id]
        with patch("hems.telemetry.cleanup.er.async_get", return_value=registry, create=True), \
             patch("hems.telemetry.cleanup.er.async_entries_for_config_entry", side_effect=entries, create=True):
            remove_retired_sources(hass, entry)
            self.assertEqual(entry.options, {**kept, "discharge_limits": limits})
            self.assertIn("ev_power", old_options)  # Saved options are copied before updating.
            self.assertEqual(set(entities), {"sensor.car_power", "sensor.hems_grid", "sensor.other", "number.peak_reserve", "button.stop_hems"})
            self.assertEqual(registry.async_remove.call_count, 8)
            # Repeated setup does not rewrite settings or remove more entities.
            remove_retired_sources(hass, entry)
            hass.config_entries.async_update_entry.assert_called_once()
            self.assertEqual(registry.async_remove.call_count, 8)


if __name__ == "__main__":
    unittest.main()
