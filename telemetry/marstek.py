"""Resolve existing Marstek entities and normalize battery and PV readings.

Uses registry roles so renamed entities still work. Supplies fresh values,
native ranges and observed setting changes to the coordinator and control layer.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from ..models.battery import Battery, Capabilities, NativeRange, WorkMode
from ..const import POWER_UNITS
from ..models.readings import Reading, scaled_number

MARSTEK = "marstek_modbus"
BATTERY_DEVICES = "battery_devices"
MEASURED_PV = "measured_pv"
_BATTERY_AGE = timedelta(seconds=25)
_PV_AGE = timedelta(seconds=75)
TOP_UP_MAX_AGE = _BATTERY_AGE
_TOP_UP_ROLES = {
    "rs485_control_mode": "switch",
    "set_charge_power": "number",
    "force_mode": "select",
}
_ROLES = {
    "battery_soc": "sensor",
    "ac_power": "sensor",
    "modbus_connection": "binary_sensor",
    "user_work_mode": "select",
    "max_charge_power": "number",
    "max_discharge_power": "number",
    "charging_cutoff_capacity": "number",
    "discharging_cutoff_capacity": "number",
    "charge_to_soc": "number",
    **_TOP_UP_ROLES,
}
_REQUIRED = {"battery_soc", "ac_power", "user_work_mode", "max_charge_power", "max_discharge_power"}
_SETTINGS = {
    "user_work_mode",
    "max_charge_power",
    "max_discharge_power",
    "charging_cutoff_capacity",
    "discharging_cutoff_capacity",
}


@dataclass(frozen=True, slots=True)
class NativeSettingChange:
    """An observed native-setting transition with its time and attributed source.

    A HA state change is useful for detecting edits but does not confirm execution.
    """

    battery: str
    setting: str
    previous: str | float
    current: str | float
    observed_at: datetime
    source: str


@dataclass(frozen=True, slots=True)
class TopUpControls:
    """Bound HA entity IDs for RS485 charging, its power ceiling and SOC target.

    The optional SOC binding may be missing while stop controls remain available.
    """

    control: str
    power: str
    mode: str
    charge_limit: str
    soc_target: str | None = None


def _setting_value(state: State | None, setting: str) -> str | float | None:
    if (
        state is None
        or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        or state.attributes.get("restored")
    ):
        return None
    if setting == "user_work_mode":
        return state.state if state.state in WorkMode else None
    unit = "%" if setting.endswith("_capacity") else "W"
    reading = read_number(state, {unit: 1.0}, implicit_unit=unit)
    if reading is None or unit == "%" and reading.value > 100:
        return None
    return reading.value


def roles(hass: HomeAssistant, device_id: str) -> dict[str, str]:
    """Resolve renamed entities using Marstek's own registry semantic keys."""
    found: dict[str, list[str]] = {}
    for entity in er.async_entries_for_device(er.async_get(hass), device_id):
        key = entity.translation_key
        if key == "set_forcible_charge_power":
            key = "set_charge_power"
        if (
            entity.platform == MARSTEK
            and entity.disabled_by is None
            and key is not None
            and _ROLES.get(key) == entity.domain
        ):
            found.setdefault(key, []).append(entity.entity_id)
    return {key: ids[0] for key, ids in found.items() if len(ids) == 1}


def has_battery_bindings(hass: HomeAssistant, device_id: str) -> bool:
    return _REQUIRED <= roles(hass, device_id).keys()


def discover_devices(hass: HomeAssistant) -> list[str]:
    registry = dr.async_get(hass)
    return sorted(
        {
            device.id
            for entry in hass.config_entries.async_entries(MARSTEK)
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
            if has_battery_bindings(hass, device.id)
        }
    )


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


def _range(state: State | None, unit: str) -> NativeRange | None:
    if state is None or state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in (unit, None):
        return None
    values = tuple(state.attributes.get(k) for k in ("min", "max", "step"))
    if not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v) and v == int(v)
        for v in values
    ):
        return None
    low, high, step = map(int, values)
    return NativeRange(low, high, step) if 0 <= low <= high and step > 0 else None


def top_up_soc_range(hass: HomeAssistant, controls: TopUpControls, now: datetime) -> NativeRange | None:
    """The enabled target command's advertised range, from a fresh physical report."""
    return _range(fresh_state(hass, controls.soc_target, now, TOP_UP_MAX_AGE), "%")


class MarstekTelemetry:
    """Read the selected batteries and expose their verified entity bindings.

    Rejects stale or invalid readings, preserves report times, and reports native
    setting transitions. Firmware behavior permissions are supplied separately.
    """

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        self._hass = hass
        self._options = options
        self._roles = {device: roles(hass, device) for device in options.get(BATTERY_DEVICES, ())}
        registry = dr.async_get(hass)
        self.names = {}
        for slot, key in enumerate(self._roles, 1):
            device = registry.async_get(key)
            name = (device.name_by_user or device.name) if device else None
            self.names[key] = name or f"Battery {slot}"
        self._settings = {
            entity_id: (device, setting)
            for device, mapping in self._roles.items()
            for setting, entity_id in mapping.items()
            if setting in _SETTINGS
        }

    @property
    def entity_ids(self) -> set[str]:
        loads = {self._options[MEASURED_PV]} if MEASURED_PV in self._options else set()
        return loads.union(*(mapping.values() for mapping in self._roles.values()))

    def top_up_controls(self) -> dict[str, TopUpControls]:
        """Resolve currently enabled force controls for the selected battery devices."""
        return {
            device: TopUpControls(
                mapping["rs485_control_mode"],
                mapping["set_charge_power"],
                mapping["force_mode"],
                mapping["max_charge_power"],
                mapping.get("charge_to_soc"),
            )
            for device in self._roles
            if _TOP_UP_ROLES.keys() | {"max_charge_power"}
            <= (mapping := roles(self._hass, device)).keys()
        }

    def control_entity(self, device: str, setting: str) -> str | None:
        """Only the bound Marstek entity, never a caller-supplied service target."""
        if setting not in _SETTINGS:
            return None
        bound = self._roles.get(device, {}).get(setting)
        return bound if bound and roles(self._hass, device).get(setting) == bound else None

    def control_readback(self, device: str, setting: str, now: datetime) -> Reading | None:
        target = self.control_entity(device, setting)
        state = fresh_state(self._hass, target, now, _BATTERY_AGE)
        value = _setting_value(state, setting)
        if state is None or value is None:
            return None
        return Reading(value, state.last_reported)

    def setting_change(
        self, entity_id: str, old: State | None, new: State | None
    ) -> NativeSettingChange | None:
        if new is None or (binding := self._settings.get(entity_id)) is None:
            return None
        device, setting = binding
        previous, current = _setting_value(old, setting), _setting_value(new, setting)
        if previous is None or current is None or previous == current:
            return None  # Report real transitions, not restores, gaps, or numeric echo.
        return NativeSettingChange(
            device,
            setting,
            previous,
            current,
            new.last_changed,
            "ha_user_context" if new.context.user_id else "unattributed",
        )

    def batteries(self, now: datetime) -> tuple[Battery, ...]:
        return tuple(self._battery(device, mapping, now) for device, mapping in self._roles.items())

    def _battery(self, device: str, mapping: dict[str, str], now: datetime) -> Battery:
        def state(key: str) -> State | None:
            return fresh_state(self._hass, mapping.get(key), now, _BATTERY_AGE)

        link = state("modbus_connection")
        if "modbus_connection" in mapping and (link is None or link.state != "on"):
            return Battery(key=device, capabilities=Capabilities())
        soc = read_number(state("battery_soc"), {"%": 1.0})
        ac = read_number(state("ac_power"), POWER_UNITS, signed=True)
        mode = state("user_work_mode")
        charge, discharge = state("max_charge_power"), state("max_discharge_power")
        charge_soc, discharge_soc = (
            state("charging_cutoff_capacity"),
            state("discharging_cutoff_capacity"),
        )
        normalized = (
            read_number(charge, {"W": 1.0}, implicit_unit="W"),
            read_number(discharge, {"W": 1.0}, implicit_unit="W"),
            read_number(charge_soc, {"%": 1.0}, implicit_unit="%"),
            read_number(discharge_soc, {"%": 1.0}, implicit_unit="%"),
        )
        return Battery(
            key=device,
            soc=soc.value if soc is not None and 0 <= soc.value <= 100 else None,
            ac=ac,
            mode=WorkMode(mode.state) if mode is not None and mode.state in WorkMode else None,
            max_charge_w=normalized[0].value if normalized[0] else None,
            max_discharge_w=normalized[1].value if normalized[1] else None,
            charge_cutoff=normalized[2].value if normalized[2] else None,
            discharge_cutoff=normalized[3].value if normalized[3] else None,
            capabilities=Capabilities(
                self_mode=mode is not None and WorkMode.SELF in mode.attributes.get("options", ()),
                charge_w=_range(charge, "W"),
                discharge_w=_range(discharge, "W"),
                charge_soc=_range(charge_soc, "%"),
                discharge_soc=_range(discharge_soc, "%"),
                # Exposed ranges do not prove zero-limit behavior, SOC stop,
                # solar-only charging, or safe mode transitions on this firmware.
            ),
        )

    def solar(self, now: datetime) -> Reading[float] | None:
        state = fresh_state(self._hass, self._options.get(MEASURED_PV), now, _PV_AGE)
        return read_number(state, POWER_UNITS)
