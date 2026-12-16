"""Expose HEMS measurements, forecasts and control explanations as HA sensors.

Reads the coordinator's evaluated state and manager status, with attributes for
per-battery targets and readbacks. Sensor access does not dispatch device commands.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import HemsConfigEntry
from .models.battery import Setting, Strategy, WorkMode
from .planning.capacity import CapacityAssessment, EnergySource, Risk
from .const import DOMAIN
from .coordinator import HemsCoordinator
from .models.state import HemsState
from .diagnostics import readback, summary
from .control.permissions import Permission


@dataclass(frozen=True, kw_only=True)
class HemsSensorDescription(SensorEntityDescription):
    """HA sensor metadata paired with a function that reads one HemsState value."""

    value: Callable[[HemsState], float | str | datetime | None]


def _capacity_metric(
    key: str,
    measure: Callable[[CapacityAssessment], float | None],
    device_class: SensorDeviceClass = SensorDeviceClass.POWER,
    unit: str = UnitOfPower.WATT,
    *,
    history: bool = False,
) -> HemsSensorDescription:
    return HemsSensorDescription(
        key=key,
        translation_key=key,
        device_class=device_class,
        native_unit_of_measurement=unit,
        state_class=SensorStateClass.MEASUREMENT if history else None,
        suggested_display_precision=1 if unit == UnitOfEnergy.WATT_HOUR else 0,
        value=lambda s: measure(s.capacity),
    )


def _power_metric(
    key: str, measure: Callable[[HemsState], float | None]
) -> HemsSensorDescription:
    return HemsSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=measure,
    )


def _fleet_power(state: HemsState, direction: int) -> float | None:
    if len(state.fleet) != 3 or any(b.ac is None for b in state.fleet):
        return None
    return sum(max(0.0, direction * b.ac.value) for b in state.fleet)


def _fleet_soc(state: HemsState) -> float | None:
    if len(state.fleet) != 3 or any(b.soc is None or not 0 <= b.soc <= 100 for b in state.fleet):
        return None
    return sum(b.soc for b in state.fleet) / len(state.fleet)  # Three equal 5.12 kWh ratings.


# These expose troubleshooting details and intermediate calculations rather
# than everyday operating information.
OPTIONAL_DIAGNOSTICS = frozenset({
    "verified_discharge",
    "underlying_net_demand",
    "quarter_energy_source", "elapsed_average",
    "quarter_demand_so_far", "remaining_allowed_average",
    "quarter_import_low", "quarter_import_high", "quarter_budget",
    "remaining_budget", "remaining_quarter", "elapsed_quarter", "last_success",
})


SENSORS = (
    HemsSensorDescription(
        key="battery_management",
        translation_key="battery_management",
        value=lambda s: None,  # Uses the active controller.
    ),
    HemsSensorDescription(
        key="meter_status",
        translation_key="meter_status",
        device_class=SensorDeviceClass.ENUM,
        options=["ready", "degraded"],
        value=lambda s: "ready" if s.meter_ready else "degraded",
    ),
    _power_metric("grid_import", lambda s: max(0, s.meter.power.value) if s.meter.power else None),
    _power_metric("grid_export", lambda s: max(0, -s.meter.power.value) if s.meter.power else None),
    _power_metric("measured_solar", lambda s: s.measured_pv.value if s.measured_pv else None),
    _power_metric("fleet_charge", lambda s: _fleet_power(s, -1)),
    _power_metric("fleet_discharge", lambda s: _fleet_power(s, 1)),
    HemsSensorDescription(
        key="fleet_soc",
        translation_key="fleet_soc",
        native_unit_of_measurement="%",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=_fleet_soc,
    ),
    HemsSensorDescription(
        key="live_readiness",
        translation_key="live_readiness",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s: "armed" if s.live.armed else "blocked",
    ),
    HemsSensorDescription(
        key="last_success",
        translation_key="last_success",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s: s.last_success.replace(second=0, microsecond=0) if s.last_success else None,
    ),
    HemsSensorDescription(
        key="verified_discharge",
        translation_key="verified_discharge",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        value=lambda s: s.live.authorized_discharge_w,
    ),
    HemsSensorDescription(
        key="battery_strategy",
        translation_key="battery_strategy",
        device_class=SensorDeviceClass.ENUM,
        options=[*Strategy, "inactive", "waiting", "top_up", "releasing_top_up"],
        value=lambda s: None,  # Resolved from the active controllers below.
    ),
    HemsSensorDescription(
        key="underlying_net_demand",
        translation_key="underlying_net_demand",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        value=lambda s: s.net_demand_w,
    ),
    HemsSensorDescription(
        key="capacity_status",
        translation_key="capacity_status",
        device_class=SensorDeviceClass.ENUM,
        options=list(Risk),
        value=lambda s: s.capacity.risk,
    ),
    HemsSensorDescription(
        key="quarter_energy_source",
        translation_key="quarter_energy_source",
        device_class=SensorDeviceClass.ENUM,
        options=list(EnergySource),
        value=lambda s: s.capacity.evidence.source if s.capacity.evidence else None,
    ),
    _capacity_metric("elapsed_average", lambda c: c.elapsed_average_w),
    _capacity_metric("quarter_demand_so_far", lambda c: c.quarter_demand_so_far_w),
    _capacity_metric("predicted_quarter_average", lambda c: c.predicted_final_w, history=True),
    _capacity_metric("required_reduction", lambda c: c.required_reduction_w),
    _capacity_metric("remaining_allowed_average", lambda c: c.remaining_allowed_average_w),
    _capacity_metric(
        "quarter_import_low",
        lambda c: c.evidence.low_wh if c.evidence else None,
        SensorDeviceClass.ENERGY,
        UnitOfEnergy.WATT_HOUR,
    ),
    _capacity_metric(
        "quarter_import_high",
        lambda c: c.evidence.high_wh if c.evidence else None,
        SensorDeviceClass.ENERGY,
        UnitOfEnergy.WATT_HOUR,
    ),
    _capacity_metric(
        "quarter_budget",
        lambda c: c.budget_wh,
        SensorDeviceClass.ENERGY,
        UnitOfEnergy.WATT_HOUR,
    ),
    _capacity_metric(
        "remaining_budget",
        lambda c: c.remaining_budget_wh,
        SensorDeviceClass.ENERGY,
        UnitOfEnergy.WATT_HOUR,
    ),
    _capacity_metric(
        "remaining_quarter",
        lambda c: c.remaining_s,
        SensorDeviceClass.DURATION,
        UnitOfTime.SECONDS,
    ),
    _capacity_metric(
        "elapsed_quarter",
        lambda c: c.elapsed_s,
        SensorDeviceClass.DURATION,
        UnitOfTime.SECONDS,
    ),
)

# Retain existing measurement IDs; the live strategy gets a new identity on upgrade.
# Disabling an output entity never disables collection of its source measurement.
SENSORS = tuple(
    replace(
        description,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    )
    if description.key in OPTIONAL_DIAGNOSTICS else description
    for description in SENSORS
)


async def async_setup_entry(
    hass: HomeAssistant, entry: HemsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Expose real control decisions and measurements."""
    # Remove retired copies on upgrade, including previously disabled entities.
    # Match only this entry's HEMS sensor outputs, never the source meter entities.
    registry = er.async_get(hass)
    retired_ids = {
        f"{entry.entry_id}_{key}"
        for key in ("grid_power", "import_energy", "tariff_register", "monthly_peak", "capacity_target")
    }
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == "sensor" and entity.platform == DOMAIN and entity.unique_id in retired_ids:
            registry.async_remove(entity.entity_id)
    async_add_entities(HemsSensor(entry, description) for description in SENSORS)


class HemsSensor(CoordinatorEntity[HemsCoordinator], SensorEntity):
    """Present one HEMS value with the related status and diagnostic attributes.

    Strategy and management sensors use the manager's current control state;
    measured values come from the published coordinator snapshot.
    """

    _attr_has_entity_name = True
    _unrecorded_attributes = frozenset(
        {"source_ages_s", "last_successful_evaluation", "actual_readbacks", "observed_loads"}
    )
    entity_description: HemsSensorDescription

    def __init__(self, entry: HemsConfigEntry, description: HemsSensorDescription) -> None:
        super().__init__(entry.runtime_data)
        self.entity_description = description
        key = "live_battery_strategy" if description.key == "battery_strategy" else description.key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="HEMS",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> float | str | datetime | None:
        if self.entity_description.key == "battery_strategy":
            return self.coordinator.battery_control.battery_strategy_state
        if self.entity_description.key == "battery_management":
            return self.coordinator.battery_control.battery_control_status
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict | None:
        if self.entity_description.key == "battery_management":
            return self._household_batteries()
        if self.entity_description.key == "live_readiness":
            result = summary(self.coordinator)
            result["peak_protection_reserve_pct"] = self.coordinator.battery_control.peak_reserve
            return result
        if self.entity_description.key == "verified_discharge":
            return {
                "reason": "Approved envelope for armed native capabilities, not delivered power."
            }
        if self.entity_description.key != "battery_strategy":
            return None
        plan = self.coordinator.data.live.plan if self.coordinator.data.live.armed else None
        names = self.coordinator.telemetry.marstek.names
        return {
            "decision_reason": self.coordinator.battery_control.battery_control_status,
            "top_up_status": self.coordinator.top_up.status,
            "peak_protection_reserve_pct": plan.reserve if plan else None,
            "blockers": plan.blocked if plan else (),
            "planned_targets": [
                {
                    "battery": names[t.key],
                    "reserve_pct": t.reserve,
                    "max_discharge_w": t.discharge_w,
                    "max_charge_w": t.charge_w,
                    "discharge_cutoff_pct": t.discharge_cutoff,
                    "charge_cutoff_pct": t.charge_cutoff,
                    "preferred_mode": "anti_feed" if t.grid is None else t.grid.method,
                }
                for t in (plan.targets if plan else ())
            ],
            "recent_native_setting_changes": [
                {
                    "battery": names[change.battery],
                    "setting": change.setting,
                    "previous": change.previous,
                    "current": change.current,
                    "observed_at": change.observed_at.isoformat(),
                    "source": change.source,
                }
                for change in self.coordinator.data.native_setting_changes
            ],
            "actual_readbacks": [
                readback(b, names[b.key], self.coordinator.last_battery_readbacks.get(b.key))
                for b in self.coordinator.data.fleet
            ],
        }

    def _household_batteries(self) -> dict:
        c = self.coordinator
        request = c.battery_control.discharge_request
        result = []
        for b in c.data.fleet:
            proof = c.battery_control.permissions.get(b.key, Permission())
            pending = request is not None and request.battery == b.key
            last = c.battery_control.last_confirmed.get(b.key, {})
            result.append(
                {
                    "name": c.telemetry.marstek.names[b.key],
                    "charge_pct": b.soc,
                    "power_w": round(b.ac.value) if b.ac is not None else None,
                    "mode": {
                        WorkMode.SELF: "Self Consumption",
                        WorkMode.MANUAL: "Manual",
                        WorkMode.TRADE: "Trade",
                    }.get(b.mode, "Not available"),
                    "reported_limit_w": None if pending else b.max_discharge_w,
                    "requested_limit_w": request.value if pending else None,
                    "last_confirmed_limit_w": last.get("value")
                    if last.get("setting") == Setting.DISCHARGE_W
                    else None,
                    "management": c.battery_control.unit_status(b.key),
                    "remaining_checks": proof.discharge_requirements(),
                }
            )
        return {
            "batteries": result,
            "capacity_protection": c.battery_control.capacity_status,
        }
