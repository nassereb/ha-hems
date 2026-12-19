"""Expose Stop HEMS as a Home Assistant button."""

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .const import DOMAIN
from .coordinator import HemsCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([StopHems(entry)])


class StopHems(CoordinatorEntity[HemsCoordinator], ButtonEntity):
    """Save both household controls as off and start releasing any active top-up."""

    _attr_has_entity_name = True
    _attr_translation_key = "stop_hems"

    def __init__(self, entry: HemsConfigEntry) -> None:
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_stop_hems"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="HEMS", entry_type=DeviceEntryType.SERVICE
        )

    async def async_press(self) -> None:
        self.coordinator.battery_control.stop_automatic()
