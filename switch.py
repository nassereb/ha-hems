"""Household battery controls and advanced per-battery permissions."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .const import AUTOMATIC_MANAGEMENT, CAPACITY_PROTECTION, DOMAIN, WINTER_PRESERVATION
from .coordinator import HemsCoordinator
from .control.executor import async_require_admin
from .control.permissions import Control
from .settings import SHOW_NOTICES


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities(
        [
            SimulationNotices(entry),
            OffPeakTopUpSwitch(entry),
            *(
                HouseholdSwitch(entry, key)
                for key in (AUTOMATIC_MANAGEMENT, CAPACITY_PROTECTION, WINTER_PRESERVATION)
            ),
            *(
                NativeControlSwitch(entry, key, label, scope)
                for key, label in entry.runtime_data.telemetry.marstek.names.items()
                for scope in Control
            ),
        ]
    )


class HouseholdSwitch(CoordinatorEntity[HemsCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(self, entry: HemsConfigEntry, key: str) -> None:
        super().__init__(entry.runtime_data)
        self._key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="HEMS", entry_type=DeviceEntryType.SERVICE
        )

    @property
    def is_on(self) -> bool:
        if self._key == AUTOMATIC_MANAGEMENT:
            return self.coordinator.battery_control.automatic_enabled
        return self.coordinator.config_entry.options.get(self._key, True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_require_admin(self.hass, self._context)
        if self._key == AUTOMATIC_MANAGEMENT:
            self.coordinator.battery_control.start_automatic()
        else:
            self.coordinator.battery_control.set_discharge_preference(self._key, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._key == AUTOMATIC_MANAGEMENT:
            self.coordinator.battery_control.stop_automatic(include_top_up=False)
        else:
            await async_require_admin(self.hass, self._context)
            self.coordinator.battery_control.set_discharge_preference(self._key, False)
        self.async_write_ha_state()


class OffPeakTopUpSwitch(CoordinatorEntity[HemsCoordinator], SwitchEntity):
    """Persist the operator's top-up choice across restarts and reloads."""

    _attr_has_entity_name = True
    _attr_name = "Off-peak battery top-up"
    _attr_icon = "mdi:battery-clock-outline"

    def __init__(self, entry: HemsConfigEntry) -> None:
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_off_peak_top_up"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="HEMS", entry_type=DeviceEntryType.SERVICE
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.battery_control.top_up_enabled

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        top_up = self.coordinator.top_up
        return {
            "status": top_up.status,
            "battery": top_up.battery,
            "target_charge_pct": top_up.target_soc,
            "configured_charge_power_w": top_up.configured_charge_w,
            "active_charge_power_w": top_up.charge_w if top_up.engaged else None,
            "resets_on_restart": False,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_require_admin(self.hass, self._context)
        self.coordinator.battery_control.set_top_up(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.battery_control.set_top_up(False)
        self.async_write_ha_state()


class SimulationNotices(CoordinatorEntity[HemsCoordinator], SwitchEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = SHOW_NOTICES

    def __init__(self, entry: HemsConfigEntry) -> None:
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.entry_id}_{SHOW_NOTICES}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="HEMS",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.config_entry.options.get(SHOW_NOTICES, True)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._set_preference(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._set_preference(False)

    def _set_preference(self, enabled: bool) -> None:
        self.coordinator.update_simulation_options(
            {**self.coordinator.config_entry.options, SHOW_NOTICES: enabled}
        )


_LABEL = {
    Control.DISCHARGE: "Native discharge cap",
    Control.CHARGE: "Native solar charge cap",
    Control.MODE: "Native return to Self Consumption",
    Control.RESERVE: "Native SOC reserve",
    Control.CAPACITY: "Native capacity override",
}


class NativeControlSwitch(CoordinatorEntity[HemsCoordinator], SwitchEntity):
    """Explicit session arming for one commissioned capability on one bound unit."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: HemsConfigEntry, key: str, label: str, scope: Control) -> None:
        super().__init__(entry.runtime_data)
        self._key = key
        self._scope = scope
        self._attr_name = f"{label} {_LABEL[scope]}"
        self._attr_unique_id = f"{entry.entry_id}_native_{key}_{scope}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="HEMS", entry_type=DeviceEntryType.SERVICE
        )

    @property
    def is_on(self) -> bool:
        return self._scope in self.coordinator.battery_control.armed.get(self._key, ())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        proof = self.coordinator.battery_control.permissions.get(self._key)
        return {
            "commissioning_checks_complete": bool(proof and proof.allows(self._scope)),
            "command_status": self.coordinator.battery_control.status.get(self._key, "disarmed"),
            "last_confirmed_hems_command": self.coordinator.battery_control.last_confirmed.get(self._key),
            "resets_on_restart": True,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        await async_require_admin(self.hass, self._context)
        self.coordinator.battery_control.arm_native(self._key, self._scope)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.battery_control.disarm(self._key, self._scope)
        self.async_write_ha_state()
