"""Read-only HA bindings for Ohme, Home Connect and power-only appliance monitors."""

from collections.abc import Mapping
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..models.appliances import CONTROL_MAX_AGE, Appliance, Load, Operation
from ..const import POWER_UNITS
from .marstek import fresh_state, read_number
from ..models.readings import Reading

EV_POWER = "ev_power"
EV_STATUS = "ev_status"
LOAD_SOURCES = "load_sources"
LOAD_SUGGESTIONS = {
    "washer_status": "sensor.wasmachine_operation_state",
    "washer_power": "sensor.plug_08_power",
    "dishwasher_power": "sensor.plug_06_power",
    "dryer_power": "sensor.plug_07_power",
}

_EV = {
    "charging": Operation.ACTIVE,
    "paused": Operation.PAUSED,
    "plugged_in": Operation.WAITING,
    "pending_approval": Operation.WAITING,
    "unplugged": Operation.IDLE,
    "finished": Operation.FINISHED,
}
_WASHER = {
    "run": Operation.ACTIVE,
    "pause": Operation.PAUSED,
    "delayedstart": Operation.WAITING,
    "inactive": Operation.IDLE,
    "ready": Operation.IDLE,
    "finished": Operation.FINISHED,
}


def deadline_hint(now: datetime, wall_time: str, tz: tzinfo) -> datetime | None:
    """A time-of-day, not a provider-confirmed deadline for this vehicle session."""
    try:
        wall = time.fromisoformat(wall_time)
    except ValueError:
        return None
    if wall.tzinfo is not None:
        return None
    local = now.astimezone(tz)
    for day in (local.date(), local.date() + timedelta(days=1)):
        naive = datetime.combine(day, wall)
        candidates = sorted(
            {naive.replace(tzinfo=tz, fold=fold).astimezone(UTC) for fold in (0, 1)}
        )
        valid = [item for item in candidates if item.astimezone(tz).replace(tzinfo=None) == naive]
        if not valid and naive >= local.replace(tzinfo=None):
            return None  # Spring-forward time is not a usable deadline hint.
        if future := next((item for item in valid if item >= now.astimezone(UTC)), None):
            return future
    return None


class ApplianceTelemetry:
    """Find only Ohme's documented select/time and explicit read-only selections."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any], local_tz: tzinfo) -> None:
        self._hass = hass
        self._tz = local_tz
        self._sources = dict(options.get(LOAD_SOURCES, {}))
        self._sources.update({k: options[k] for k in (EV_STATUS, EV_POWER) if k in options})
        registry = er.async_get(hass)
        status_id = self._sources.get(EV_STATUS)
        status = registry.async_get(status_id) if status_id else None
        if status and status.platform == "ohme" and status.device_id:
            for key, domain in (("charge_mode", "select"), ("target_time", "time")):
                match = [
                    row.entity_id
                    for row in er.async_entries_for_device(registry, status.device_id)
                    if row.platform == "ohme"
                    and row.domain == domain
                    and row.translation_key == key
                ]
                if len(match) == 1:
                    self._sources[key] = match[0]

    @property
    def entity_ids(self) -> set[str]:
        return set(self._sources.values())

    def read(self, now: datetime) -> tuple[Appliance, ...]:
        def state(key: str, age: timedelta = CONTROL_MAX_AGE):
            return fresh_state(self._hass, self._sources.get(key), now, age)

        def operation(key: str, mapping: dict[str, Operation]) -> Reading[Operation] | None:
            raw = state(key)
            if raw is not None and raw.state in mapping:
                return Reading(mapping[raw.state], raw.last_reported)
            return None

        mode = state("charge_mode")
        requested = state("target_time", timedelta(minutes=45))
        return (
            Appliance(
                load=Load.EV,
                operation=operation(EV_STATUS, _EV),
                power=read_number(state(EV_POWER), POWER_UNITS),
                mode=Reading(mode.state, mode.last_reported) if mode else None,
                can_pause=mode is not None and "paused" in mode.attributes.get("options", ()),
                deadline=deadline_hint(now, requested.state, self._tz) if requested else None,
                # No authoritative session/pause ownership marker is exposed by this adapter.
            ),
            Appliance(
                load=Load.WASHER,
                operation=operation("washer_status", _WASHER),
                power=read_number(state("washer_power"), POWER_UNITS),
                # Available power or an operation-state sensor does not commission the buttons.
            ),
            Appliance(
                load=Load.DISHWASHER, power=read_number(state("dishwasher_power"), POWER_UNITS)
            ),
            Appliance(load=Load.DRYER, power=read_number(state("dryer_power"), POWER_UNITS)),
        )
