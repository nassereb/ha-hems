"""Expose editable household policy settings as Home Assistant number entities.

Uses settings.py for defaults and sends edits to the household forecast or fleet.
"""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .const import CAPACITY_TARGET, DOMAIN
from .coordinator import HemsCoordinator
from .settings import NUMBERS, number_value


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(
        [
            *(HemsNumber(entry, key) for key in NUMBERS),
        ]
    )


class HemsNumber(CoordinatorEntity[HemsCoordinator], NumberEntity):
    """Display one saved numeric option and validate edits before applying them."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, entry: HemsConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{self._attr_translation_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="HEMS",
            entry_type=DeviceEntryType.SERVICE,
        )
        spec = NUMBERS[key]
        self._attr_native_min_value = spec.low
        self._attr_native_max_value = spec.high
        self._attr_native_unit_of_measurement = spec.unit

    @property
    def native_value(self) -> int | None:
        return number_value(self.coordinator.config_entry.options, self._key)

    async def async_set_native_value(self, value: float) -> None:
        try:
            if self._key == CAPACITY_TARGET:
                self.coordinator.set_capacity_target(value)
            else:
                self.coordinator.fleet.set_number(self._key, value)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
