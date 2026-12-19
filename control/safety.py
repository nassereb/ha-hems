"""Select a discharge cap using current telemetry and the fleet power budget."""

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    IDLE_W,
    SELF_CONSUMPTION_HEADROOM_W,
    UNIT_LIMIT_W,
    FleetSnapshot,
    Proposal,
    Setting,
    Target,
    capacity_fleet,
    underlying_net_demand,
)
from ..planning.capacity import Risk
from ..planning.live_battery import UNRELIABLE_METER, discharge_reserve
from ..settings import DischargeLimits


def live_stage(
    snapshot: FleetSnapshot,
    targets: tuple[Target, ...],
    limits: DischargeLimits,
    managed: set[str],
    owned_capacity: set[str],
    *,
    reserve: int,
    peak: bool,
) -> Proposal | None:
    """Recheck a planned cap against fresh readings before it can be written."""
    fleet, reserved = capacity_fleet(snapshot) if peak else (snapshot, 0)
    net = underlying_net_demand(fleet)
    if net is None or fleet.capacity_risk in UNRELIABLE_METER:
        return None

    fleet_by_key = {unit.key: unit for unit in fleet.batteries}
    # Unmanaged batteries' existing caps still consume the site allowance.
    peer_caps = {
        unit.key: max(unit.max_discharge_w, unit.ac.value)
        if unit.discharge_ready else max(UNIT_LIMIT_W, unit.ac.value)
        for unit in fleet.batteries
    }
    total_caps = sum(peer_caps.values())
    fleet_ready_for_increase = all(
        unit.discharge_ready
        and (unit.key in managed or unit.max_discharge_w == 0)
        and -IDLE_W <= unit.ac.value <= UNIT_LIMIT_W
        and unit.ac.value <= unit.max_discharge_w + DISCHARGE_STOP_TOLERANCE_W
        for unit in fleet.batteries
    )
    increase = None
    recovering = peak and fleet.capacity_risk is Risk.WITHIN_TARGET
    headroom = SELF_CONSUMPTION_HEADROOM_W if net > 0 and not peak else 0
    demand = max(0, net + headroom)
    for target in targets:
        key = target.key
        battery = fleet_by_key.get(key)
        if battery is None or key not in managed or not battery.discharge_ready:
            continue
        current = battery.max_discharge_w
        peers = total_caps - peer_caps[key]
        available = max(0, limits.site_w - reserved - peers)
        allowance = min(available, limits.unit_limit(key))
        floor = discharge_reserve(battery, limits, reserve)
        requested = min(target.discharge_w, allowance)
        if battery.soc <= floor or net <= 0:
            requested = 0
        if recovering:
            requested = min(requested, current) if key in owned_capacity else 0
        if requested > current:
            requested = min(requested, max(current, demand - peers))
        watts = battery.capabilities.discharge_w.below(requested) or 0
        if watts < current and (watts == 0 or current - watts >= 100 or current > allowance or peak):
            return Proposal(key, Setting.DISCHARGE_W, watts)
        if (
            watts > current
            and increase is None
            and fleet_ready_for_increase
            and battery.soc >= floor + (1 if current else 3)
            and (not current or watts - current >= 100 or peak)
        ):
            increase = Proposal(key, Setting.DISCHARGE_W, watts)
    return increase
