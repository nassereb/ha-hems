"""Editable HEMS policy settings and modeled per-battery limits."""

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .const import DOMAIN
from .coordinator import HemsCoordinator
from .models.appliances import RECOVERY_BOUNDS
from .settings import NUMBERS, UNIT_CAP, number_value, update_number


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(
        [
            *(HemsNumber(entry, key) for key in NUMBERS),
            *(
                HemsNumber(entry, key, slot)
                for slot in range(3)
                for key in ("charge_w", "discharge_w")
            ),
        ]
    )


class HemsNumber(CoordinatorEntity[HemsCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, entry: HemsConfigEntry, key: str, slot: int | None = None) -> None:
        super().__init__(entry.runtime_data)
        self._key = key
        self._slot = slot
        self._attr_translation_key = key if slot is None else f"battery_{slot + 1}_{key}"
        self._attr_unique_id = f"{entry.entry_id}_{self._attr_translation_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="HEMS",
            entry_type=DeviceEntryType.SERVICE,
        )
        spec = NUMBERS[key] if slot is None else UNIT_CAP
        self._attr_native_min_value = spec.low
        self._attr_native_max_value = spec.high
        self._attr_native_unit_of_measurement = spec.unit

    def _device(self) -> str | None:
        fleet = self.coordinator.data.fleet
        return fleet[self._slot].key if self._slot is not None and self._slot < len(fleet) else None

    @property
    def available(self) -> bool:
        return super().available and (self._slot is None or self._device() is not None)

    @property
    def native_value(self) -> int | None:
        device = self._device()
        if self._slot is not None and device is None:
            return None
        return number_value(self.coordinator.config_entry.options, self._key, device)

    @property
    def extra_state_attributes(self) -> dict:
        device = self._device()
        return {
            "simulation_only": self._slot is not None or self._key in RECOVERY_BOUNDS,
            "selected_battery": self.coordinator.telemetry.marstek.names.get(device),
        }

    async def async_set_native_value(self, value: float) -> None:
        device = self._device()
        if self._slot is not None and device is None:
            raise HomeAssistantError("Select the Marstek fleet in HEMS options first.")
        try:
            options = update_number(self.coordinator.config_entry.options, self._key, value, device)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        self.coordinator.update_simulation_options(options)
