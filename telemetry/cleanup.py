"""Remove obsolete HEMS options and entities during integration startup.

Cleans up retired EV monitoring and winter/threshold controls from older versions
using known HEMS entity identities, leaving current controls and readings in place.
"""

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def remove_retired_sources(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove retired monitoring and battery policy controls."""
    options = dict(entry.options)
    for key in ("ev_power", "ev_status", "winter_profile", "winter_preservation",
                "discharge_threshold_w", "discharge_hysteresis_w"):
        options.pop(key, None)
    if options != entry.options:
        hass.config_entries.async_update_entry(entry, options=options)

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and (entity.domain, entity.unique_id) in {
                (domain, f"{entry.entry_id}_{key}")
                for domain, key in (
                    ("sensor", "ev_power"), ("switch", "winter_preservation"),
                    ("number", "discharge_threshold_w"), ("number", "discharge_hysteresis_w"),
                )
            }
        ):
            registry.async_remove(entity.entity_id)
