"""Allocate native discharge caps for household demand and quarter-hour peaks."""

from dataclasses import replace
from math import isfinite

from ..models.battery import (
    IDLE_W,
    SELF_CONSUMPTION_HEADROOM_W,
    UNIT_LIMIT_W,
    Battery,
    BatteryPlan,
    FleetSnapshot,
    Strategy,
    Target,
    WorkMode,
    capacity_fleet,
    underlying_net_demand,
)
from ..settings import BatteryPolicy, DischargeLimits
from .capacity import Risk

PEAK_RISK = {Risk.AT_RISK, Risk.UNAVOIDABLE}
UNRELIABLE_METER = {Risk.STALE, Risk.METER_CONFLICT}


def discharge_reserve(battery: Battery, limits: DischargeLimits, reserve: int) -> int:
    cutoff = battery.discharge_cutoff
    native = battery.capabilities.discharge_soc
    if cutoff is not None and native is not None and native.accepts(cutoff):
        reserve = max(reserve, int(cutoff))
    return max(reserve, limits.minimum_soc.get(battery.key, 0))


def plan_discharge(
    snapshot: FleetSnapshot,
    managed: set[str],
    limits: DischargeLimits,
    policy: BatteryPolicy,
    *,
    peak: bool,
) -> BatteryPlan:
    """Prefer fuller batteries and retain existing allocations at similar charge levels."""
    if not snapshot.batteries:
        return BatteryPlan(Strategy.NOT_CONFIGURED)
    fleet, reserved = capacity_fleet(snapshot) if peak else (snapshot, 0)
    net = underlying_net_demand(fleet)
    reserve = policy.emergency_soc_reserve if peak else policy.peak_soc_reserve
    partial = len(fleet.batteries) < len(snapshot.batteries)
    blocked = []
    if partial:
        blocked.append("some_batteries_unavailable_for_capacity")
    targets = tuple(Target(b.key, discharge_reserve(b, limits, reserve)) for b in fleet.batteries)

    if net is None or fleet.capacity_risk in UNRELIABLE_METER:
        blocked.append("unavailable_or_unaligned_battery_data")
        return BatteryPlan(Strategy.DEGRADED, net, policy.peak_soc_reserve, targets, tuple(blocked))

    power = [b.ac.value for b in fleet.batteries]
    if any(w > IDLE_W for w in power) and any(w < -IDLE_W for w in power):
        blocked.append("opposing_battery_flows")
    if any(w > UNIT_LIMIT_W for w in power) or sum(max(0, w) for w in power) > limits.site_w:
        blocked.append("observed_ac_limit_exceeded")
    if "opposing_battery_flows" in blocked or "observed_ac_limit_exceeded" in blocked:
        return BatteryPlan(Strategy.DEGRADED, net, policy.peak_soc_reserve, targets, tuple(blocked))

    if peak:
        reduction = fleet.peak_correction_w
        if reduction is None:
            reduction = fleet.reduction_w
        if reduction is None or not isfinite(reduction):
            reduction = 0
        demand = min(net, sum(max(0, w) for w in power) + reduction)
        if fleet.capacity_risk is Risk.UNAVOIDABLE:
            demand = net
        strategy = Strategy.CAPACITY
    elif net > 0:
        demand = net + SELF_CONSUMPTION_HEADROOM_W
        strategy = Strategy.SELF_CONSUMPTION
    else:
        demand = 0
        strategy = Strategy.SOLAR if net < 0 else Strategy.PRESERVE

    remaining = max(0, min(demand, limits.site_w - reserved))
    eligible = [
        (battery, target)
        for battery, target in zip(fleet.batteries, targets, strict=True)
        if battery.key in managed and battery.discharge_ready
    ]
    eligible.sort(key=lambda pair: (
        -pair[0].soc - (3 if pair[0].max_discharge_w else 0),
        not pair[0].max_discharge_w,
        pair[0].key,
    ))
    allocations = {}
    for battery, target in eligible:
        if battery.soc < target.reserve + (1 if battery.max_discharge_w else 3):
            continue
        watts = battery.capabilities.discharge_w.below(
            min(remaining, limits.unit_limit(battery.key))
        ) or 0
        if watts > 0:
            allocations[battery.key] = replace(target, discharge_w=watts)
            remaining -= watts
    result = (*allocations.values(), *(t for t in targets if t.key not in allocations))
    if strategy is Strategy.SELF_CONSUMPTION and not allocations:
        strategy = Strategy.PRESERVE
    return BatteryPlan(strategy, net, policy.peak_soc_reserve, result, tuple(blocked))
