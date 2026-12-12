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
                "load_sources": {"washer_power": "sensor.washer"}}
        entry = SimpleNamespace(entry_id="controller", options={
            **kept, "ev_power": "sensor.car_power", "ev_status": "sensor.car_status",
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
        registry = SimpleNamespace(async_remove=Mock(side_effect=entities.pop))
        def entries(registry, entry_id):
            return [row for row in entities.values() if row.config_entry_id == entry_id]
        with patch("hems.telemetry.cleanup.er.async_get", return_value=registry, create=True), \
             patch("hems.telemetry.cleanup.er.async_entries_for_config_entry", side_effect=entries, create=True):
            remove_retired_sources(hass, entry)
            self.assertEqual(entry.options, kept)
            self.assertIn("ev_power", old_options)  # Saved options are copied before updating.
            self.assertEqual(set(entities), {"sensor.car_power", "sensor.hems_grid", "sensor.other"})
            registry.async_remove.assert_called_once_with("sensor.hems_car")
            # Repeated setup does not rewrite settings or remove more entities.
            remove_retired_sources(hass, entry)
            hass.config_entries.async_update_entry.assert_called_once()
            registry.async_remove.assert_called_once()


if __name__ == "__main__":
    unittest.main()
