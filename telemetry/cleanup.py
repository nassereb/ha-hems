"""Remove retired HEMS bindings and entities when an existing installation loads."""

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def remove_retired_sources(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up HEMS's former car monitoring without touching the source integration."""
    options = dict(entry.options)
    for key in ("ev_power", "ev_status"):
        options.pop(key, None)
    if options != entry.options:
        hass.config_entries.async_update_entry(entry, options=options)

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and entity.domain == "sensor"
            and entity.unique_id == f"{entry.entry_id}_ev_power"
        ):
            registry.async_remove(entity.entity_id)
