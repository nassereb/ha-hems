"""Read fresh Home Assistant states and normalize numeric reports."""

from datetime import datetime, timedelta

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State

from ..models.readings import Reading, scaled_number


def fresh_state(
    hass: HomeAssistant, entity_id: str | None, now: datetime, max_age: timedelta
) -> State | None:
    state = hass.states.get(entity_id) if entity_id is not None else None
    if (
        state is None
        or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        or state.attributes.get("restored")
        or not Reading(state.state, state.last_reported).is_fresh(now, max_age)
    ):
        return None
    return state


def read_number(
    state: State | None,
    units: dict[str, float],
    *,
    signed: bool = False,
    implicit_unit: str | None = None,
) -> Reading[float] | None:
    if state is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or implicit_unit
    value = scaled_number(state.state, unit, units, allow_negative=signed)
    return Reading(value, state.last_reported) if value is not None else None
