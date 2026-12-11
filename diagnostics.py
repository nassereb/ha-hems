"""Commissioning evidence for the UI and a redacted HA diagnostic download."""

from datetime import datetime
from typing import TYPE_CHECKING

from .models.battery import Battery, Strategy
from .planning.capacity import Risk
from .const import MODE
from .models.readings import Reading

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import HemsConfigEntry
    from .coordinator import HemsCoordinator
    from .models.state import HemsState


COMMISSIONING = {
    "Electrical": "Circuit limits, combined inverter allowance including PV, Synergrid and Fluvius",
    "Marstek firmware": "Shared P1, zero/cross-mode limits, SOC cutoffs, fallback and restart",
    "Solar above 80%": "Native solar-only behavior and safe cutoff transitions",
    "BasicFix tariff": "Confirm contract periods; the meter register alone is not authorization",
    "Off-peak expiry": "Native one-shot expiry, 80% SOC stop and verified cancellation without HA",
    "EV no-start interlock": "Verified no-start window, not a cloud status or target time",
    "Ohme ownership": "No authoritative session-bound pause proof for automatic resumption",
    "Bosch wash control": "Pause/resume and remote control not commissioned; monitor-only",
    "Automation ownership": "Reconcile existing manual and legacy writers before any live control",
}

_REASONS = {
    Strategy.NOT_CONFIGURED: "Select the three Marstek devices in HEMS options.",
    Strategy.DEGRADED: "Readings are missing, stale, unaligned, or conflict with safety limits.",
    Strategy.PRESERVE: "Preserve the active SOC reserve or wait for sustained demand.",
    Strategy.SELF_CONSUMPTION: "Sustained net demand allows a modeled native discharge limit.",
    Strategy.SOLAR: "Measured PV and battery-compensated export indicate a solar surplus.",
    Strategy.GRID_CHARGE: "A modeled off-peak window and headroom meet policy.",
    Strategy.GRID_BLOCKED: "The optional grid charge did not clear its interlocks.",
    Strategy.EV_PRIORITY: "An active, reserved, or unknown EV session inhibits grid charging.",
    Strategy.CAPACITY: "Quarter-hour capacity risk takes priority over ordinary reserve behavior.",
    Strategy.WAIT_EV: "At capacity risk, reassess EV relief before increasing native discharge.",
}


def decision_reason(strategy: Strategy) -> str:
    return _REASONS[strategy]


def _age(reading: Reading | None, now: datetime) -> float | None:
    return round(max(0.0, (now - reading.reported_at).total_seconds()), 1) if reading else None


def battery_available(b: Battery) -> bool:
    return b.ac is not None and b.soc is not None and 0 <= b.soc <= 100 and b.mode is not None


def readback(b: Battery, name: str, last: Battery | None) -> dict:
    """Current register readings and the last usable snapshot are intentionally separate."""
    return {
        "name": name,
        "available": battery_available(b),
        "native_control_verified": b.capabilities.self_limits,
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
    strategy = coordinator.battery_control.live_battery_strategy
    ready_batteries = sum(map(battery_available, state.fleet))
    return {
        "operating_mode": "native_supervision" if state.live.armed else MODE,
        "live_readiness": "armed" if state.live.armed else "blocked",
        "capacity_risk": state.capacity.risk.value,
        "battery_strategy": strategy.value if strategy is not None else None,
        "decision_reason": coordinator.battery_control.battery_control_status,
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
            "Ohme": "Status and power available"
            if state.appliances[0].operation and state.appliances[0].power
            else "Incomplete, stale or not bound",
            "Home Connect": "Washer state available"
            if state.appliances[1].operation
            else "State unavailable or not bound",
        },
        "approved_discharge_w": state.live.authorized_discharge_w,
        "commissioning": COMMISSIONING,
    }


def resume_blockers(state: HemsState) -> list[str]:
    blockers = []
    if not state.simulation.coordination.paused:
        blockers.append("No proven HEMS-owned pause.")
    if state.capacity.risk is not Risk.WITHIN_TARGET or state.simulation.batteries.net_demand_w is None:
        blockers.append("Fresh capacity headroom is not established.")
    for appliance in state.appliances[:2]:
        if not appliance.can_resume:
            blockers.append(
                f"{appliance.load.value.upper()}: automatic resumption is not commissioned."
            )
    return blockers


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: HemsConfigEntry) -> dict:
    """HA's diagnostics download; never include the entry configuration or stored ownership."""
    return summary(entry.runtime_data)
