"""Evaluate native discharge targets and the next allowed cap change."""

from collections.abc import Set
from dataclasses import replace
from math import isfinite

from ..const import BATTERY_MAX_AGE
from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    IDLE_W,
    UNIT_LIMIT_W,
    Battery,
    BatteryPlan,
    DischargeCommand,
    DischargeGoal,
    FleetSnapshot,
    Strategy,
    Target,
    available_discharge_power,
)
from ..settings import DischargeLimits

TOP_UP_PENDING = "off_peak_top_up_pending"


def _discharge_reserve(battery: Battery, limits: DischargeLimits, reserve: int) -> int:
    cutoff = battery.discharge_cutoff
    native = battery.capabilities.discharge_soc
    if cutoff is not None and native is not None and native.accepts(cutoff):
        reserve = max(reserve, int(cutoff))
    return max(reserve, limits.minimum_soc.get(battery.key, 0))


def allocate_discharge(
    snapshot: FleetSnapshot,
    managed: set[str],
    limits: DischargeLimits,
    goal: DischargeGoal,
    *,
    charging: str | None = None,
    owned_capacity: Set[str] = frozenset(),
) -> tuple[BatteryPlan, DischargeCommand | None]:
    """Allocate a fleet request and propose the next safe native cap change."""
    if not snapshot.batteries:
        return BatteryPlan(Strategy.NOT_CONFIGURED), None
    fleet, reserved = _available_fleet(snapshot, goal, charging) if goal.allow_partial else (snapshot, 0)
    targets = tuple(Target(b.key, _discharge_reserve(b, limits, goal.reserve)) for b in fleet.batteries)

    if goal.hold_until_soc is not None and any(
        b.soc is None or not goal.hold_until_soc <= b.soc <= 100 for b in fleet.batteries
    ):
        # Closing a known cap needs no grid estimate or SOC reading.
        stop = next((
            DischargeCommand(b.key, 0)
            for b in fleet.batteries
            if b.key in managed and b.discharge_cap_ready and b.max_discharge_w > 0
            and b.ac is not None and b.ac.is_fresh(fleet.now, BATTERY_MAX_AGE)
        ), None)
        return BatteryPlan(
            Strategy.PRESERVE, goal.ordinary_reserve, targets, (TOP_UP_PENDING,),
        ), stop

    blocked = []
    if len(fleet.batteries) < len(snapshot.batteries):
        blocked.append("some_batteries_unavailable_for_capacity")
    if goal.strategy is Strategy.DEGRADED or any(
        unit.ac is None or not isfinite(unit.ac.value) or not unit.ac.is_fresh(fleet.now, BATTERY_MAX_AGE)
        for unit in fleet.batteries
    ):
        blocked.append("unavailable_or_unaligned_battery_data")
        return BatteryPlan(
            Strategy.DEGRADED, goal.ordinary_reserve, targets, tuple(blocked),
        ), None

    power = [b.ac.value for b in fleet.batteries]
    opposing_flows = any(w > IDLE_W for w in power) and any(w < -IDLE_W for w in power)
    exceeds_limit = any(w > UNIT_LIMIT_W for w in power) or sum(max(0, w) for w in power) > limits.site_w
    if opposing_flows:
        blocked.append("opposing_battery_flows")
    if exceeds_limit:
        blocked.append("observed_ac_limit_exceeded")
    unsafe_flow = opposing_flows or exceeds_limit
    strategy = Strategy.DEGRADED if unsafe_flow else goal.strategy
    demand = 0 if unsafe_flow else goal.watts
    targets = _allocate(fleet, targets, managed, limits, remaining=min(demand, limits.site_w - reserved))
    if strategy is Strategy.SELF_CONSUMPTION and not any(t.discharge_w for t in targets):
        strategy = Strategy.PRESERVE
    plan = BatteryPlan(strategy, goal.ordinary_reserve, targets, tuple(blocked))
    proposal = _next_cap(
        fleet, targets, limits, managed, owned_capacity, reserved=reserved, goal=goal,
    )
    return plan, proposal


def _available_fleet(
    snapshot: FleetSnapshot, goal: DischargeGoal, charging: str | None,
) -> tuple[FleetSnapshot, float]:
    """Use independently ready batteries and reserve site power for excluded peers."""
    eligible = []
    reserved = 0.0
    for unit in snapshot.batteries:
        power = available_discharge_power(unit, snapshot.now)
        if unit.key != charging and power is not None and goal.reports and goal.reports.includes(power):
            eligible.append(unit)
            continue
        cap, ac = unit.max_discharge_w, unit.ac
        reserved += max(
            cap if cap is not None and isfinite(cap) and cap >= 0 else UNIT_LIMIT_W,
            max(0, ac.value) if ac is not None and isfinite(ac.value)
            and ac.is_fresh(snapshot.now, BATTERY_MAX_AGE) else 0,
        )
    return replace(snapshot, batteries=tuple(eligible)), reserved


def _allocate(
    fleet: FleetSnapshot, targets: tuple[Target, ...], managed: set[str],
    limits: DischargeLimits, *, remaining: float,
) -> tuple[Target, ...]:
    if remaining <= 0:
        return targets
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
    return (*allocations.values(), *(t for t in targets if t.key not in allocations))


def _next_cap(
    fleet: FleetSnapshot, targets: tuple[Target, ...], limits: DischargeLimits,
    managed: set[str], owned_capacity: Set[str], *, reserved: float, goal: DischargeGoal,
) -> DischargeCommand | None:
    """Apply the remaining fleet budget and make reductions before increases."""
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
        and unit.ac.value >= -IDLE_W
        and unit.ac.value <= unit.max_discharge_w + DISCHARGE_STOP_TOLERANCE_W
        for unit in fleet.batteries
    )
    increase = None
    peak = goal.allow_partial
    for target in targets:
        key = target.key
        battery = fleet_by_key.get(key)
        if battery is None or key not in managed or not battery.discharge_ready:
            continue
        current = battery.max_discharge_w
        peers = total_caps - peer_caps[key]
        allowance = max(0, min(limits.unit_limit(key), limits.site_w - reserved - peers))
        requested = min(target.discharge_w, allowance, max(current, goal.increase_budget_w - peers))
        if goal.reduce_owned_only:
            requested = min(requested, current) if key in owned_capacity else 0
        watts = battery.capabilities.discharge_w.below(requested) or 0
        if watts < current and (watts == 0 or current - watts >= 100 or current > allowance or peak):
            return DischargeCommand(key, watts, peak)
        if (
            watts > current
            and increase is None
            and fleet_ready_for_increase
            and (not current or watts - current >= 100 or peak)
        ):
            increase = DischargeCommand(key, watts, peak)
    return increase
