"""Explain source readiness, battery readbacks and control decisions.

Provides bounded summaries for HA entities and a redacted diagnostics download,
keeping current observations distinct from previously usable battery readings.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from .models.battery import IDLE_W, TOP_UP_PENDING, Battery, FleetStatus, Strategy, WorkMode
from .models.appliances import Load
from .models.readings import Reading

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import HemsConfigEntry
    from .coordinator import HemsCoordinator


def _age(reading: Reading | None, now: datetime) -> float | None:
    return round(max(0.0, (now - reading.reported_at).total_seconds()), 1) if reading else None


def battery_available(b: Battery) -> bool:
    return b.ac is not None and b.soc is not None and 0 <= b.soc <= 100 and b.mode is not None


def readback(b: Battery, name: str, last: Battery | None) -> dict:
    """Current register readings and the last usable snapshot are intentionally separate."""
    return {
        "name": name,
        "available": battery_available(b),
        "soc_pct": b.soc,
        "ac_w": round(b.ac.value) if b.ac is not None else None,
        "mode": b.mode.value if b.mode is not None else None,
        "max_charge_w": b.max_charge_w,
        "max_discharge_w": b.max_discharge_w,
        "charge_cutoff_pct": b.charge_cutoff,
        "discharge_cutoff_pct": b.discharge_cutoff,
        "last_observed_at": last.ac.reported_at.isoformat() if last and last.ac else None,
        "last_observed_mode": last.mode.value if last and last.mode else None,
    }


def _show_top_up(status: FleetStatus) -> bool:
    plan = status.plan
    return status.top_up_engaged and not (
        status.armed and plan is not None and plan.strategy is Strategy.CAPACITY
        and any(target.discharge_w for target in plan.targets)
    )


def battery_strategy(status: FleetStatus) -> str:
    if _show_top_up(status):
        if status.top_up_status == "Charging":
            return "top_up"
        if not status.top_up_enabled or status.top_up_status == "Releasing RS485 control":
            return "releasing_top_up"
        return "waiting"
    if not status.armed:
        return "inactive"
    return status.plan.strategy.value if status.plan is not None else "waiting"


def battery_control_status(status: FleetStatus, *, automatic_enabled: bool) -> str:
    plan = status.plan
    if _show_top_up(status):
        return status.top_up_status
    if automatic_enabled and status.waiting_for_readbacks:
        return "Waiting for fresh battery readings"
    if not status.armed:
        if automatic_enabled:
            return "Waiting for a battery in Self Consumption with fresh readings"
        if not status.configured:
            return "Connect your batteries in HEMS setup"
        return "Monitoring only · automatic management is off"
    if status.write_pending:
        return "Checking a new battery limit"
    if plan is None:
        return "Waiting for battery readings"
    if TOP_UP_PENDING in plan.blocked:
        return "Holding ordinary discharge until all batteries reach the top-up target"
    if plan.strategy is not Strategy.CAPACITY and any(
        unit.mode is not None and unit.mode is not WorkMode.SELF for unit in status.batteries
    ):
        return "Waiting for all batteries to be in Self Consumption"
    if plan.strategy is Strategy.PRESERVE:
        return "Saving battery energy · no household demand"
    if plan.strategy is Strategy.SELF_CONSUMPTION:
        return (
            "Allowing battery discharge to help supply your home"
            if any(target.discharge_w for target in plan.targets)
            else "Saving battery energy · reserve reached"
        )
    if plan.strategy is Strategy.CAPACITY:
        confirmed = [
            unit for unit in status.batteries
            if unit.key in status.owned_support and (unit.max_discharge_w or 0) > 0
        ]
        if any(unit.ac and unit.ac.value > IDLE_W for unit in confirmed):
            return "Batteries are helping limit quarter-hour import"
        if confirmed:
            return "Peak support cap confirmed · no discharge measured"
        if any(target.discharge_w for target in plan.targets):
            return "Peak protection · no battery support confirmed"
        return "Peak protection · no eligible battery energy"
    if plan.strategy is Strategy.SOLAR:
        return "Leaving solar charging to the batteries"
    return "Waiting for reliable meter and battery readings"


def unit_status(status: FleetStatus, key: str) -> str:
    if key not in status.armed:
        return "Monitoring only"
    if any(unit.key == key and (unit.ac is None or not unit.discharge_ready) for unit in status.batteries):
        return "Managed by HEMS · waiting for readings"
    return "Managed by HEMS"


def summary(coordinator: HemsCoordinator) -> dict:
    """A bounded presentation schema without device IDs, names, options or pause credentials."""
    state = coordinator.data
    meter = state.meter
    sources = {
        "Grid power": meter.power,
        "Import counter": meter.imported_energy,
        "Native quarter demand": meter.native_demand,
        "Monthly peak": meter.monthly_peak,
        "Meter tariff": meter.tariff_register,
        "Measured PV": state.measured_pv,
        **{f"Battery {i} AC": battery.ac for i, battery in enumerate(state.fleet, 1)},
        **{f"{appliance.load.value} power": appliance.power for appliance in state.appliances},
    }
    ready_batteries = sum(map(battery_available, state.fleet))
    control = coordinator.fleet.status()
    return {
        "live_readiness": "armed" if state.live.armed else "blocked",
        "capacity_risk": state.capacity.risk.value,
        "battery_strategy": battery_strategy(control),
        "decision_reason": battery_control_status(control, automatic_enabled=coordinator.automatic_enabled),
        "last_successful_evaluation": state.last_success.isoformat()
        if state.last_success
        else None,
        "source_ages_s": {
            name: _age(reading, state.evaluated_at) for name, reading in sources.items()
        },
        "integration_status": {
            "HomeWizard": "Grid and counter available"
            if state.meter_ready
            else "Incomplete or stale",
            "Marstek Modbus": f"{ready_batteries}/{len(state.fleet)} reporting",
            "Home Connect": "Washer state available"
            if any(a.load is Load.WASHER and a.operation for a in state.appliances)
            else "State unavailable or not bound",
        },
        "managed_discharge_limit_w": state.live.authorized_discharge_w,
    }


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: HemsConfigEntry) -> dict:
    """HA's diagnostics download; never include the entry configuration or stored ownership."""
    return summary(entry.runtime_data)
