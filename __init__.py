"""Home Assistant entry point for the HEMS integration.

Creates the coordinator, loads command-reconciliation state, registers entity
platforms, and manages startup/shutdown listeners and active control tasks.
"""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .coordinator import HemsCoordinator
from .telemetry.cleanup import remove_retired_sources

type HemsConfigEntry = ConfigEntry[HemsCoordinator]

PLATFORMS = (Platform.SENSOR, Platform.NUMBER, Platform.SWITCH, Platform.BUTTON)


async def async_setup_entry(hass: HomeAssistant, entry: HemsConfigEntry) -> None:
    """Set up observations and resume saved household controls when ready."""
    remove_retired_sources(hass, entry)
    coordinator = HemsCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await coordinator.async_load_ownership()
    coordinator.refresh_snapshot()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start()
    entry.async_on_unload(coordinator.stop)


async def async_unload_entry(hass: HomeAssistant, entry: HemsConfigEntry) -> None:
    """Unload platforms; Home Assistant then removes the listeners."""
    entry.runtime_data.stop()
    await entry.runtime_data.native.async_close()
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        raise ConfigEntryError("Could not unload HEMS platforms")
