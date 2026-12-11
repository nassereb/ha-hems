"""Connect the meter and batteries; keep installer settings separate from arming."""

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TimeSelector,
)

from .models.appliances import RECOVERY_BOUNDS, RECOVERY_DEFAULTS, RECOVERY_OPTIONS, Recovery
from .planning.battery import DEFAULT_WINTER, WINTER_PROFILE, parse_winter_profile
from .const import (
    CAPACITY_TARGET,
    DEFAULT_CAPACITY_TARGET_W,
    DOMAIN,
    GRID_POWER,
    IMPORT_ENERGY,
    METER_INPUTS,
    POWER_UNITS,
    TARIFF_REGISTER,
)
from .telemetry.loads import EV_POWER, EV_STATUS, LOAD_SOURCES, LOAD_SUGGESTIONS
from .telemetry.marstek import (
    BATTERY_DEVICES,
    MARSTEK,
    MEASURED_PV,
    discover_devices,
    has_battery_bindings,
)
from .control.permissions import CHECKS, NATIVE_PERMITS, NUMERICS, Permission
from .settings import NUMBERS


def _meter_suggestions(hass: HomeAssistant) -> dict[str, str]:
    """Prefer one real HomeWizard P1 device, including renamed entities."""
    devices = dr.async_get(hass)
    registry = er.async_get(hass)
    found = []
    for entry in hass.config_entries.async_entries("homewizard"):
        for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
            if device.model_id != "HWE-P1":
                continue
            rows = [
                row
                for row in er.async_entries_for_device(registry, device.id)
                if row.platform == "homewizard"
                and row.domain == "sensor"
                and row.disabled_by is None
                and hass.states.get(row.entity_id) is not None
            ]
            mapping = {}
            for key, field in METER_INPUTS.items():
                suffix = {
                    GRID_POWER: "_active_power_w",
                    IMPORT_ENERGY: "_total_power_import_kwh",
                    TARIFF_REGISTER: "_active_tariff",
                }.get(key)
                matches = [
                    row.entity_id
                    for row in rows
                    if row.entity_id == field.suggested
                    or (suffix is not None and row.unique_id.endswith(suffix))
                ]
                if len(matches) == 1:
                    mapping[key] = matches[0]
            if {GRID_POWER, IMPORT_ENERGY} <= mapping.keys() and mapping not in found:
                found.append(mapping)
    if found:
        return found[0] if len(found) == 1 else {}
    if hass.config_entries.async_entries("homewizard"):
        return {}
    # Also support a manually exposed meter using the household's conventional IDs.
    return {
        key: field.suggested
        for key, field in METER_INPUTS.items()
        if hass.states.get(field.suggested) is not None
    }


class HemsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Allow one HEMS controller, with explicit bindings independent of entity names."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> HemsOptionsFlow:
        return HemsOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Connect discovered equipment without enabling control."""
        self._async_abort_entries_match()
        errors: dict[str, str] = {}
        if user_input is not None:
            mapping = {key: value for key, value in user_input.items() if key in METER_INPUTS}
            devices = user_input.get(BATTERY_DEVICES) or []
            errors = self._validate(mapping)
            if not _valid_fleet(self.hass, devices):
                errors[BATTERY_DEVICES] = "invalid_fleet"
            if not errors:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                options = {BATTERY_DEVICES: devices} if devices else {}
                if devices:
                    options.update(_ohme_suggestions(self.hass))
                return self.async_create_entry(title="HEMS", data=mapping, options=options)
        return self._show("user", user_input, errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Remap sensors without changing the simulation-only operating mode."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            reserved = {
                entry.options[key]
                for key in (EV_POWER, EV_STATUS, MEASURED_PV)
                if key in entry.options
            } | set(entry.options.get(LOAD_SOURCES, {}).values())
            errors = self._validate(user_input, reserved=reserved)
            if not errors:
                options = dict(entry.options)
                if user_input != entry.data:
                    options.pop(NATIVE_PERMITS, None)
                return self.async_update_reload_and_abort(entry, data=user_input, options=options)
        return self._show("reconfigure", entry.data if user_input is None else user_input, errors)

    def _show(
        self, step: str, current: Mapping[str, Any] | None, errors: dict[str, str]
    ) -> ConfigFlowResult:
        fields = self._schema()
        if step == "user":
            fields = {
                **fields,
                probatio.Optional(BATTERY_DEVICES): _battery_selector(),
            }
        if current is None:
            current = _meter_suggestions(self.hass)
            if step == "user" and len(devices := discover_devices(self.hass)) == 3:
                current[BATTERY_DEVICES] = devices
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(fields), current),
            errors=errors,
        )

    @staticmethod
    def _schema() -> dict:
        return {
            (probatio.Required(key) if field.required else probatio.Optional(key)): EntitySelector(
                EntitySelectorConfig(
                    filter={"domain": "sensor", "device_class": field.device_class}
                )
            )
            for key, field in METER_INPUTS.items()
        }

    def _validate(
        self, mapping: Mapping[str, str], *, reserved: set[str] | None = None
    ) -> dict[str, str]:
        registry = er.async_get(self.hass)
        seen = set(reserved or ())
        p1_device = None
        errors: dict[str, str] = {}
        for key, field in METER_INPUTS.items():
            entity_id = mapping.get(key)
            if entity_id is None and not field.required:
                continue
            if entity_id is None or (state := self.hass.states.get(entity_id)) is None:
                errors[key] = "entity_missing"
                continue
            entity = registry.async_get(entity_id)
            if state.domain != "sensor" or (entity is not None and entity.platform == DOMAIN):
                errors[key] = "invalid_entity"
            elif (
                field.units is not None
                and state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in field.units
            ):
                errors[key] = "invalid_unit"
            elif entity_id in seen:
                errors[key] = "duplicate_entity"
            elif entity and entity.platform == "homewizard" and entity.device_id is not None:
                if p1_device is None:
                    p1_device = entity.device_id
                elif p1_device != entity.device_id:
                    errors[key] = "different_meter"
            seen.add(entity_id)
        return errors


def _battery_selector() -> DeviceSelector:
    return DeviceSelector(DeviceSelectorConfig(filter={"integration": MARSTEK}, multiple=True))


def _valid_fleet(hass: HomeAssistant, devices: list[str]) -> bool:
    if not devices:
        return True
    return len(set(devices)) == len(devices) == 3 and all(
        has_battery_bindings(hass, device) for device in devices
    )


def _ohme_suggestions(hass: HomeAssistant) -> dict[str, str]:
    registry = er.async_get(hass)
    power = registry.async_get("sensor.ohme_home_go_power")
    status = registry.async_get("sensor.ohme_home_go_status")
    if (
        power
        and status
        and power.platform == status.platform == "ohme"
        and power.device_id is not None
        and power.device_id == status.device_id
        and hass.states.get(power.entity_id) is not None
        and hass.states.get(status.entity_id) is not None
    ):
        return {EV_POWER: power.entity_id, EV_STATUS: status.entity_id}
    return {}


class HemsOptionsFlow(OptionsFlowWithReload):
    """Set mappings, policy and verified commissioning evidence, never runtime arming."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        saved_fleet = tuple(self.config_entry.options.get(BATTERY_DEVICES, ()))
        native_sections = {f"native_battery_{i}": key for i, key in enumerate(saved_fleet, 1)}
        if user_input is not None:
            target = user_input[CAPACITY_TARGET]
            try:
                NUMBERS[CAPACITY_TARGET].validate(target)
            except ValueError:
                errors[CAPACITY_TARGET] = "invalid_target"
            errors.update(self._validate_bindings(user_input))
            try:
                parse_winter_profile(user_input.get(WINTER_PROFILE))
            except KeyError, ValueError, TypeError:
                errors[WINTER_PROFILE] = "invalid_reserves"
            try:
                Recovery.from_options(user_input.get(RECOVERY_OPTIONS))
            except ValueError, TypeError:
                errors[RECOVERY_OPTIONS] = "invalid_recovery"
            permits = dict(self.config_entry.options.get(NATIVE_PERMITS, {}))
            submitted_fleet = tuple(user_input.get(BATTERY_DEVICES) or ())
            if submitted_fleet != saved_fleet:
                # Commissioning is bound to the reviewed physical inventory and slots.
                permits = {}
                if any(any(user_input.get(field, {}).values()) for field in native_sections):
                    errors["base"] = "save_bindings_before_commissioning"
            else:
                for field, key in native_sections.items():
                    if field in user_input:
                        try:
                            permits[key] = asdict(Permission.parse(user_input[field]))
                        except TypeError, ValueError, AttributeError:
                            errors["base"] = "invalid_native_commissioning"
            if not errors:
                options = dict(self.config_entry.options)
                for key in (EV_POWER, EV_STATUS, MEASURED_PV):
                    options.pop(key, None)
                return self.async_create_entry(
                    title="",
                    data={
                        **options,
                        BATTERY_DEVICES: [],
                        **{k: v for k, v in user_input.items() if k not in native_sections},
                        NATIVE_PERMITS: permits,
                    },
                )
            current = user_input
        else:
            current = dict(self.config_entry.options)
            if BATTERY_DEVICES not in current and len(devices := discover_devices(self.hass)) == 3:
                current[BATTERY_DEVICES] = devices
            if not self.config_entry.options or BATTERY_DEVICES not in self.config_entry.options:
                for key, entity in _ohme_suggestions(self.hass).items():
                    current.setdefault(key, entity)
        load_editors = {}
        selected_loads = current.get(LOAD_SOURCES, {})
        for key, suggested in LOAD_SUGGESTIONS.items():
            saved_source = selected_loads.get(key)
            if LOAD_SOURCES not in self.config_entry.options and self.hass.states.get(suggested):
                saved_source = saved_source or suggested
            metadata = {"suggested_value": saved_source} if saved_source else None
            load_editors[probatio.Optional(key, description=metadata)] = EntitySelector(
                EntitySelectorConfig(
                    filter={
                        "domain": "sensor",
                        **(
                            {"integration": "home_connect"}
                            if key == "washer_status"
                            else {"device_class": "power"}
                        ),
                    }
                )
            )
        recovery_editors = {}
        saved_recovery = current.get(RECOVERY_OPTIONS, {})
        for key, (low, high) in RECOVERY_BOUNDS.items():
            default = RECOVERY_DEFAULTS[key]
            recovery_editors[probatio.Required(key, default=saved_recovery.get(key, default))] = (
                NumberSelector(
                    NumberSelectorConfig(
                        min=low,
                        max=high,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W" if key == "margin_w" else "s",
                    )
                )
            )
        period_editors = {}
        saved = current.get(WINTER_PROFILE, {})
        for i, (start, reserve) in enumerate(DEFAULT_WINTER, 1):
            time_key, reserve_key = f"start_{i}", f"reserve_{i}"
            period_editors[
                probatio.Required(time_key, default=saved.get(time_key, start.isoformat()))
            ] = TimeSelector()
            period_editors[
                probatio.Required(reserve_key, default=saved.get(reserve_key, reserve))
            ] = NumberSelector(
                NumberSelectorConfig(min=10, max=100, step=1, unit_of_measurement="%")
            )
        native_editors = {}
        for field, key in native_sections.items():
            saved = dict(self.config_entry.options.get(NATIVE_PERMITS, {}).get(key, {}))
            saved.update(current.get(field, {}))
            native_editors[probatio.Optional(field)] = section(
                probatio.Schema(
                    {
                        **{
                            probatio.Required(name, default=saved.get(name, 0)): NumberSelector(
                                NumberSelectorConfig(
                                    min=0,
                                    max=high,
                                    step=1,
                                    mode=NumberSelectorMode.BOX,
                                    unit_of_measurement="%" if name == "floor_pct" else "W",
                                )
                            )
                            for name, high in NUMERICS.items()
                        },
                        **{
                            probatio.Required(
                                name, default=saved.get(name, False)
                            ): BooleanSelector()
                            for name in CHECKS
                        },
                    }
                ),
                {"collapsed": True},
            )
        schema = probatio.Schema(
            {
                probatio.Required(
                    CAPACITY_TARGET, default=DEFAULT_CAPACITY_TARGET_W
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=NUMBERS[CAPACITY_TARGET].low,
                        max=NUMBERS[CAPACITY_TARGET].high,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="W",
                    )
                ),
                probatio.Optional(BATTERY_DEVICES): _battery_selector(),
                probatio.Optional(EV_POWER): EntitySelector(
                    EntitySelectorConfig(
                        filter={"domain": "sensor", "integration": "ohme", "device_class": "power"}
                    )
                ),
                probatio.Optional(EV_STATUS): EntitySelector(
                    EntitySelectorConfig(filter={"domain": "sensor", "integration": "ohme"})
                ),
                probatio.Optional(MEASURED_PV): EntitySelector(
                    EntitySelectorConfig(filter={"domain": "sensor", "device_class": "power"})
                ),
                probatio.Optional(WINTER_PROFILE): section(
                    probatio.Schema(period_editors), {"collapsed": True}
                ),
                probatio.Optional(LOAD_SOURCES): section(
                    probatio.Schema(load_editors), {"collapsed": True}
                ),
                probatio.Optional(RECOVERY_OPTIONS): section(
                    probatio.Schema(recovery_editors), {"collapsed": True}
                ),
                **native_editors,
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, current),
            errors=errors,
        )

    def _validate_bindings(self, data: Mapping[str, Any]) -> dict[str, str]:
        devices = data.get(BATTERY_DEVICES) or []
        errors: dict[str, str] = {}
        if not _valid_fleet(self.hass, devices):
            errors[BATTERY_DEVICES] = "invalid_fleet"
        registry = er.async_get(self.hass)
        seen = set(self.config_entry.data.values())
        for key in (EV_POWER, EV_STATUS, MEASURED_PV):
            if (entity_id := data.get(key)) is None:
                continue
            state = self.hass.states.get(entity_id)
            entity = registry.async_get(entity_id)
            if (
                state is None
                or entity_id in seen
                or state.domain != "sensor"
                or (key in (EV_STATUS, EV_POWER) and (entity is None or entity.platform != "ohme"))
                or (
                    key != EV_STATUS
                    and state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) not in POWER_UNITS
                )
                or (key == EV_STATUS and "charging" not in state.attributes.get("options", ()))
                or (
                    key == MEASURED_PV
                    and entity is not None
                    and entity.platform in {DOMAIN, MARSTEK, "forecast_solar", "homewizard", "ohme"}
                )
            ):
                errors[key] = "invalid_source"
            seen.add(entity_id)
        if not errors and EV_POWER in data and EV_STATUS in data:
            if (
                registry.async_get(data[EV_POWER]).device_id
                != registry.async_get(data[EV_STATUS]).device_id
            ):
                errors[EV_STATUS] = "invalid_source"
        for key, entity_id in (data.get(LOAD_SOURCES) or {}).items():
            state = self.hass.states.get(entity_id)
            entity = registry.async_get(entity_id)
            valid = state is not None and state.domain == "sensor" and entity_id not in seen
            if key == "washer_status":
                valid = valid and entity is not None and entity.platform == "home_connect"
            else:
                valid = (
                    valid
                    and state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) in POWER_UNITS
                    and (
                        entity is None
                        or entity.platform
                        not in {DOMAIN, MARSTEK, "ohme", "forecast_solar", "homewizard"}
                    )
                )
            if not valid:
                errors[LOAD_SOURCES] = "invalid_source"
            seen.add(entity_id)
        return errors
