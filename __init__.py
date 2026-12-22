"""Home Assistant entry point for the HEMS integration.

Creates the coordinator, registers entity platforms, and manages
startup/shutdown listeners and active control tasks.
"""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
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
    coordinator.refresh_snapshot()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start()
    entry.async_on_unload(coordinator.stop)

    async def stop_on_shutdown(_event: Event) -> None:
        await coordinator.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_on_shutdown))


async def async_unload_entry(hass: HomeAssistant, entry: HemsConfigEntry) -> None:
    """Unload platforms; Home Assistant then removes the listeners."""
    await entry.runtime_data.async_stop()
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        raise ConfigEntryError("Could not unload HEMS platforms")
