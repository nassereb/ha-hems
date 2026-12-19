"""Remove obsolete HEMS options and entities during integration startup.

Cleans up retired EV monitoring and winter/threshold controls from older versions
using known HEMS entity identities, leaving current controls and readings in place.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from ..const import DOMAIN
from ..models.battery import EMERGENCY_SOC, FLEET_LIMIT_W, UNIT_LIMIT_W
from ..settings import DISCHARGE_LIMITS

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def _legacy_discharge_limits(permits: Mapping) -> dict:
    site_w = FLEET_LIMIT_W
    unit_w = {}
    minimum_soc = {}
    for key, record in permits.items():
        if not isinstance(record, Mapping):
            continue
        for field, lower, upper in (
            ("site_discharge_w", 1, FLEET_LIMIT_W),
            ("unit_discharge_w", 1, UNIT_LIMIT_W),
            ("floor_pct", EMERGENCY_SOC, 99),
        ):
            value = record.get(field)
            if type(value) not in (int, float) or not lower <= value <= upper or value != int(value):
                continue
            if field == "site_discharge_w":
                site_w = min(site_w, int(value))
            elif field == "unit_discharge_w":
                unit_w[key] = int(value)
            else:
                minimum_soc[key] = int(value)
    return {"site_w": site_w, "unit_w": unit_w, "minimum_soc": minimum_soc}


def remove_retired_sources(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove retired monitoring and battery policy controls."""
    options = dict(entry.options)
    for key in ("ev_power", "ev_status", "winter_profile", "winter_preservation",
                "discharge_threshold_w", "discharge_hysteresis_w", "solar_soc_target"):
        options.pop(key, None)
    permits = options.pop("native_permits", None)
    if isinstance(permits, Mapping) and permits and DISCHARGE_LIMITS not in options:
        options[DISCHARGE_LIMITS] = _legacy_discharge_limits(permits)
    if options != entry.options:
        hass.config_entries.async_update_entry(entry, options=options)

    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.platform != DOMAIN:
            continue
        if (
            (entity.domain, entity.unique_id) in {
                (domain, f"{entry.entry_id}_{key}")
                for domain, key in (
                    ("sensor", "ev_power"), ("switch", "winter_preservation"),
                    ("number", "discharge_threshold_w"), ("number", "discharge_hysteresis_w"),
                    ("number", "solar_soc_target"),
                )
            }
            or entity.domain == "switch" and entity.unique_id.startswith(f"{entry.entry_id}_native_")
            or entity.domain == "button" and entity.unique_id.startswith(f"{entry.entry_id}_native_reconcile_")
        ):
            registry.async_remove(entity.entity_id)
