"""Expose explicit stop and command-reconciliation actions as HA buttons.

Stop HEMS disarms management and asks top-up to release its battery. Acknowledge
clears an uncertain native-command record after inspection, without replaying it.
"""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .const import DOMAIN
from .coordinator import HemsCoordinator
from .control.executor import async_require_admin


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(
        [
            StopHems(entry),
            *(
                NativeReconciliation(entry, key, label)
                for key, label in entry.runtime_data.telemetry.marstek.names.items()
            ),
        ]
    )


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


class NativeReconciliation(CoordinatorEntity[HemsCoordinator], ButtonEntity):
    """Acknowledge one battery's uncertain command after an administrator checks it.

    Clears the reconciliation block without resending the command or directly arming.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: HemsConfigEntry, key: str, label: str) -> None:
        super().__init__(entry.runtime_data)
        self._key = key
        self._attr_name = f"{label} Acknowledge native command after checking battery"
        self._attr_unique_id = f"{entry.entry_id}_native_reconcile_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="HEMS", entry_type=DeviceEntryType.SERVICE
        )

    async def async_press(self) -> None:
        await async_require_admin(self.hass, self._context)
        await self.coordinator.battery_control.async_acknowledge(self._key)
