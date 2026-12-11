"""Single safety gate for staged simulation proposals; deliberately no executor."""

from collections.abc import Mapping
from math import isfinite

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    FLEET_LIMIT_W,
    GRID_SOC,
    IDLE_W,
    SOLAR_SOC,
    UNIT_LIMIT_W,
    Battery,
    EvState,
    FleetSnapshot,
    Proposal,
    Setting,
    SiteLimits,
    Target,
    WorkMode,
    underlying_net_demand,
)
from ..planning.capacity import Risk
from .permissions import OWNER_CAPACITY_FLOOR_PCT, SOLAR_LIMIT_W, Control, Permission
from ..settings import UnitCaps

type GateResult = tuple[tuple[Proposal, ...], tuple[str, ...]]


def _watts_ok(value: float | None) -> bool:
    return value is not None and isfinite(value) and value >= 0


def _shape_ok(s: FleetSnapshot, targets: tuple[Target, ...]) -> bool:
    charge = sum(t.charge_w for t in targets)
    discharge = sum(t.discharge_w for t in targets)
    return (
        tuple(b.key for b in s.batteries) == tuple(t.key for t in targets)
        and len({t.key for t in targets}) == len(targets)
        and not (charge and discharge)
        and max(charge, discharge) <= FLEET_LIMIT_W
        and sum(t.grid is not None for t in targets) <= 1
        and all(
            0 <= t.charge_w <= UNIT_LIMIT_W
            and 0 <= t.discharge_w <= UNIT_LIMIT_W
            and 0 <= t.reserve <= 100
            and (not t.charge_w or t.solar or t.grid is not None)
            and (t.grid is None or (t.grid.watts == t.charge_w > 0 and not t.solar))
            and (t.charge_cutoff is None or 0 <= t.charge_cutoff <= SOLAR_SOC)
            and (t.discharge_cutoff is None or 0 <= t.discharge_cutoff <= t.reserve <= 100)
            for t in targets
        )
    )


def _limits_work(b: Battery) -> bool:
    return (
        b.capabilities.self_limits
        if b.mode is WorkMode.SELF
        else (b.mode is not None and b.capabilities.limits_across_modes)
    )


def _power_setting_ok(b: Battery, setting: Setting, watts: int, *, solar: bool = False) -> bool:
    caps = b.capabilities
    limits, zero = (
        (caps.charge_w, caps.zero_charge)
        if setting is Setting.CHARGE_W
        else (caps.discharge_w, caps.zero_discharge)
    )
    return (
        _limits_work(b)
        and 0 <= watts <= (SOLAR_LIMIT_W if solar else UNIT_LIMIT_W)
        and limits is not None
        and limits.accepts(watts)
        and (watts > 0 or zero)
    )


def _zeroed(b: Battery, setting: Setting) -> bool:
    observed = b.max_charge_w if setting is Setting.CHARGE_W else b.max_discharge_w
    return observed == 0 and _power_setting_ok(b, setting, 0)


def stage(
    s: FleetSnapshot,
    site: SiteLimits,
    targets: tuple[Target, ...],
    *,
    aligned: bool,
    can_increase: bool,
    grid_eligible: bool,
    unit_caps: Mapping[str, UnitCaps] | None = None,
) -> GateResult:
    """Propose reductions before increases; never assume a proposal changed the readback."""
    if not _shape_ok(s, targets):
        return (), ("invalid_fleet_plan",)
    caps_by_unit = unit_caps or {}
    if any(
        t.charge_w > caps_by_unit.get(t.key, UnitCaps()).charge_w
        or t.discharge_w > caps_by_unit.get(t.key, UnitCaps()).discharge_w
        for t in targets
    ):
        return (), ("invalid_fleet_plan",)
    paired = tuple(zip(s.batteries, targets, strict=True))
    stops = []
    blocked: set[str] = set()
    for b, t in paired:
        if b.grid_lease is None:
            continue
        if (
            b.grid_lease == t.grid
            and grid_eligible
            and t.charge_cutoff is not None
            and b.charge_cutoff == t.charge_cutoff <= GRID_SOC
            and b.soc is not None
            and b.soc < t.charge_cutoff
            and b.max_charge_w == b.grid_lease.watts
            and b.grid_lease.expires_at.utcoffset() is not None
            and s.now < b.grid_lease.expires_at
            and aligned
            and s.ev is EvState.IDLE
            and s.off_peak_until is not None
            and s.ev_quiet_until is not None
            and b.grid_lease.expires_at <= min(s.off_peak_until, s.ev_quiet_until)
            and site.charge_w is not None
            and b.grid_lease.watts <= min(UNIT_LIMIT_W, site.charge_w)
            and all(unit is b or _zeroed(unit, Setting.CHARGE_W) for unit in s.batteries)
            and all(
                _zeroed(unit, Setting.DISCHARGE_W)
                and unit.ac is not None
                and unit.ac.value <= IDLE_W
                for unit in s.batteries
            )
        ):
            continue
        if b.capabilities.bounded_grid == b.grid_lease.method:
            stops.append(Proposal(b.key, Setting.STOP_GRID, None))
        else:
            blocked.add("grid_stop_unverified")
    if stops or blocked:
        return tuple(stops), tuple(sorted(blocked | {"wait_for_grid_stop_readback"}))

    charge_total = sum(t.charge_w for t in targets)
    discharge_total = sum(t.discharge_w for t in targets)
    if discharge_total and (site.discharge_w is None or discharge_total > site.discharge_w):
        blocked.add("site_discharge_limit_unverified_or_exceeded")
    if charge_total and (site.charge_w is None or charge_total > site.charge_w):
        blocked.add("site_charge_limit_unverified_or_exceeded")
    if not site.shared_p1 and sum(bool(t.charge_w or t.discharge_w) for t in targets) > 1:
        blocked.add("shared_p1_coordination_unverified")

    reductions = []
    present_discharge = sum(b.max_discharge_w or 0 for b in s.batteries)
    for b, t in paired:
        for field, current, desired in (
            (Setting.DISCHARGE_W, b.max_discharge_w, t.discharge_w),
            # A bounded grid lease owns its own charge limit, not a free-standing write.
            (Setting.CHARGE_W, b.max_charge_w, t.charge_w if t.grid is None else 0),
        ):
            if b.grid_lease is not None and field is Setting.CHARGE_W:
                continue
            if not _watts_ok(current) or current <= desired:
                continue
            if (
                field is Setting.DISCHARGE_W
                and discharge_total
                and desired > 0
                and s.capacity_risk not in {Risk.AT_RISK, Risk.UNAVOIDABLE}
                and b.mode is WorkMode.SELF
                and 0 < current - desired < 100
                and current <= min(UNIT_LIMIT_W, caps_by_unit.get(b.key, UnitCaps()).discharge_w)
                and site.discharge_w is not None
                and present_discharge <= min(FLEET_LIMIT_W, site.discharge_w)
            ):
                continue  # Avoid ordinary small retunes without relaxing any verified ceiling.
            if _power_setting_ok(b, field, desired):
                reductions.append(Proposal(b.key, field, desired))
            else:
                blocked.add("zero_or_limit_behavior_unverified")
    if reductions:
        return tuple(reductions), tuple(sorted(blocked | {"wait_for_limit_readback"}))

    # A verified increase in the native SOC floor curtails discharge, including after an override.
    for b, t in paired:
        c = b.capabilities
        if (
            not t.solar
            and b.mode is WorkMode.SELF
            and c.native_soc_limits
            and c.charge_soc is not None
            and c.charge_soc.accepts(GRID_SOC)
            and b.charge_cutoff is not None
            and b.charge_cutoff > GRID_SOC
            and b.grid_lease is None
            and _zeroed(b, Setting.CHARGE_W)
            and b.ac is not None
            and b.ac.value >= -IDLE_W
        ):
            return (Proposal(b.key, Setting.CHARGE_SOC, GRID_SOC),), tuple(sorted(blocked))
        if (
            t.discharge_cutoff is not None
            and b.discharge_cutoff is not None
            and t.discharge_cutoff > b.discharge_cutoff
            and b.mode is WorkMode.SELF
            and c.native_soc_limits
            and c.effective_floor is not None
            and t.discharge_cutoff >= c.effective_floor
            and (
                s.capacity_risk not in {Risk.AT_RISK, Risk.UNAVOIDABLE}
                or b.discharge_cutoff < c.effective_floor
            )
            and c.discharge_soc is not None
            and c.discharge_soc.accepts(t.discharge_cutoff)
        ):
            return (Proposal(b.key, Setting.DISCHARGE_SOC, t.discharge_cutoff),), tuple(
                sorted(blocked)
            )

    if not (charge_total or discharge_total):
        return (), tuple(sorted(blocked))
    net = underlying_net_demand(s)
    if (
        charge_total
        and any(t.solar for t in targets)
        and (
            net is None
            or s.solar_w is None
            or not isfinite(s.solar_w)
            or charge_total > min(-net, s.solar_w)
        )
    ):
        blocked.add("genuine_solar_surplus_unverified")
    if s.capacity_risk in {Risk.STALE, Risk.METER_CONFLICT}:
        blocked.add("capacity_inputs_unreliable")
    if discharge_total and not (
        s.ev is EvState.IDLE
        or (
            s.capacity_risk in {Risk.AT_RISK, Risk.UNAVOIDABLE}
            and (s.ev is EvState.RESERVED or s.ev_intervention_exhausted and s.ev is EvState.ACTIVE)
        )
    ):
        blocked.add("ev_discharge_interlock")
    if (
        not aligned
        or net is None
        or any(
            not _watts_ok(b.max_charge_w) or not _watts_ok(b.max_discharge_w) or b.mode is None
            for b in s.batteries
        )
    ):
        blocked.add("fleet_telemetry_incomplete")
    if not can_increase:
        blocked.add("settling_after_native_change")
    if blocked:
        return (), tuple(sorted(blocked))

    opposing = Setting.CHARGE_W if discharge_total else Setting.DISCHARGE_W
    if any(not _zeroed(b, opposing) for b in s.batteries):
        return (), ("opposing_direction_not_verified_off",)
    if any(
        (b.ac.value < -IDLE_W if discharge_total else b.ac.value > IDLE_W)
        or abs(b.ac.value) > UNIT_LIMIT_W
        for b in s.batteries
    ):
        return (), ("wait_for_ac_power_readback",)

    # Even non-target batteries count toward the ceiling until their configured caps are read back.
    current_field = "max_discharge_w" if discharge_total else "max_charge_w"
    cap = min(FLEET_LIMIT_W, site.discharge_w if discharge_total else site.charge_w)
    present = sum(getattr(b, current_field) for b in s.batteries)
    ordered = sorted(
        paired,
        key=lambda pair: ((-1 if discharge_total else 1) * (pair[0].soc or 0), pair[0].key),
    )
    for b, t in ordered:
        requested = t.discharge_w or t.charge_w
        if not requested:
            continue
        c = b.capabilities
        previous = getattr(b, current_field)
        if present - previous + requested > cap:
            blocked.add("aggregate_readback_limit")
            continue
        if b.mode is not WorkMode.SELF and b.grid_lease is None:
            if (
                c.self_mode
                and c.safe_self_transition
                and c.limits_across_modes
                and c.self_limits
                and _zeroed(b, Setting.CHARGE_W)
                and _zeroed(b, Setting.DISCHARGE_W)
                and abs(b.ac.value) <= IDLE_W
            ):
                return (Proposal(b.key, Setting.MODE, WorkMode.SELF),), tuple(sorted(blocked))
            blocked.add("native_mode_transition_unverified")
            continue
        if any(other.key != b.key and other.mode is not WorkMode.SELF for other in s.batteries):
            blocked.add("other_native_modes_not_reconciled")
            continue
        if t.discharge_w:
            if not (
                _power_setting_ok(b, Setting.DISCHARGE_W, requested)
                and c.effective_floor is not None
                and b.soc is not None
                and max(t.reserve, c.effective_floor) < b.soc <= 100
            ):
                blocked.add("discharge_limits_or_soc_floor_unverified")
                continue
            if (
                not c.native_soc_limits
                or b.discharge_cutoff is None
                or t.discharge_cutoff is None
                or c.discharge_soc is None
                or not c.discharge_soc.accepts(t.discharge_cutoff)
                or t.discharge_cutoff < c.effective_floor
            ):
                blocked.add("discharge_cutoff_unverified")
                continue
            if b.discharge_cutoff != t.discharge_cutoff:
                return (Proposal(b.key, Setting.DISCHARGE_SOC, t.discharge_cutoff),), tuple(
                    sorted(blocked)
                )
            if b.max_discharge_w != requested and (
                not b.max_discharge_w
                or requested - b.max_discharge_w >= 100
                or s.capacity_risk in {Risk.AT_RISK, Risk.UNAVOIDABLE}
            ):
                return (Proposal(b.key, Setting.DISCHARGE_W, requested),), tuple(sorted(blocked))
            continue

        if not (
            _power_setting_ok(b, Setting.CHARGE_W, requested)
            and c.native_soc_limits
            and c.charge_soc is not None
            and t.charge_cutoff is not None
            and c.charge_soc.accepts(t.charge_cutoff)
            and b.soc is not None
            and 0 <= b.soc < t.charge_cutoff
            and b.charge_cutoff is not None
        ):
            blocked.add("charge_limits_or_soc_stop_unverified")
            continue
        if t.grid is not None:
            if not (
                grid_eligible
                and s.ev is EvState.IDLE
                and c.bounded_grid == t.grid.method
                and c.limits_across_modes
                and t.charge_cutoff <= GRID_SOC
                and s.off_peak_until is not None
                and s.ev_quiet_until is not None
                and t.grid.expires_at.utcoffset() is not None
                and s.now < t.grid.expires_at <= min(s.off_peak_until, s.ev_quiet_until)
            ):
                blocked.add("grid_window_or_interlock_unverified")
                continue
            if b.grid_lease is not None:
                continue
            if not all(
                _zeroed(unit, Setting.CHARGE_W) and abs(unit.ac.value) <= IDLE_W
                for unit in s.batteries
            ):
                blocked.add("wait_for_grid_start_readback")
                continue
        elif not (t.solar and c.solar_only):
            blocked.add("solar_only_operation_unverified")
            continue
        if b.charge_cutoff != t.charge_cutoff:
            return (Proposal(b.key, Setting.CHARGE_SOC, t.charge_cutoff),), tuple(sorted(blocked))
        if t.grid is not None:
            return (Proposal(b.key, Setting.START_GRID, t.grid),), tuple(sorted(blocked))
        if b.max_charge_w != requested:
            return (Proposal(b.key, Setting.CHARGE_W, requested),), tuple(sorted(blocked))
    return (), tuple(sorted(blocked))


_EMERGENCY = {Risk.AT_RISK, Risk.UNAVOIDABLE}
_METER_GOOD = {Risk.WITHIN_TARGET, Risk.WAITING, *_EMERGENCY}


def live_stage(
    s: FleetSnapshot,
    targets: tuple[Target, ...],
    permissions: Mapping[str, Permission],
    armed: Mapping[str, frozenset[Control]],
    owned_stops: Mapping[str, int],
    owned_capacity: set[str],
    *,
    ordinary_reserve: int,
    capacity_enabled: bool = True,
) -> tuple[Proposal, Control] | None:
    """Validate a single native change, independent of unrelated unarmed capabilities."""
    net = underlying_net_demand(s)
    if (
        net is None
        or s.capacity_risk not in _METER_GOOD
        or any(
            b.soc is None
            or not 0 <= b.soc <= 100
            or b.mode is None
            or not _watts_ok(b.max_discharge_w)
            or not _watts_ok(b.max_charge_w)
            for b in s.batteries
        )
    ):
        return None
    target_by_key = {target.key: target for target in targets}
    parallel_owners = (
        set(armed)
        if all(
            (proof := permissions.get(key)) is not None
            and proof.may_parallel_owner
            and bool(scopes & {Control.DISCHARGE, Control.CAPACITY})
            for key, scopes in armed.items()
        )
        else set()
    )
    increases: list[tuple[Proposal, Control]] = []
    for b in s.batteries:
        p = permissions.get(b.key)
        t = target_by_key.get(b.key)
        if p is None or t is None:
            continue
        scopes = {k for k in armed.get(b.key, ()) if p.allows(k)}
        if not scopes:
            continue
        c = b.capabilities
        ac = b.ac.value
        discharge, charge = b.max_discharge_w, b.max_charge_w

        def action(setting, value, control):
            return Proposal(b.key, setting, value), control

        def discharge_setting_ok(watts: int) -> bool:
            if p.owner_ordinary_cap:
                # Permission to request a native value, not evidence that firmware enforces it.
                return (
                    b.mode is WorkMode.SELF
                    and c.self_mode
                    and c.discharge_w is not None
                    and c.discharge_w.accepts(0)
                    and c.discharge_w.accepts(watts)
                    and 0 <= watts <= min(UNIT_LIMIT_W, p.unit_discharge_w)
                )
            return _power_setting_ok(b, Setting.DISCHARGE_W, watts)

        if b.mode is not WorkMode.SELF:
            if (
                Control.MODE in scopes
                and b.mode is WorkMode.MANUAL
                and c.self_mode
                and c.safe_self_transition
                and c.limits_across_modes
                and _zeroed(b, Setting.CHARGE_W)
                and _zeroed(b, Setting.DISCHARGE_W)
                and abs(ac) <= 5
                and b.soc > p.floor_pct
            ):
                return action(Setting.MODE, WorkMode.SELF, Control.MODE)
            continue  # Never take over active Manual or Trade.

        at_risk = capacity_enabled and s.capacity_risk in _EMERGENCY
        emergency = (
            Control.CAPACITY in scopes
            and capacity_enabled
            and (
                (at_risk and s.ev in {EvState.IDLE, EvState.RESERVED})
                or (
                    s.ev is EvState.ACTIVE
                    and s.ev_peak_correction_w is not None
                    and (
                        s.capacity_risk is Risk.AT_RISK
                        or (s.capacity_risk is Risk.WITHIN_TARGET and b.key in owned_capacity)
                    )
                )
            )
        )
        floor = max(p.floor_pct, t.reserve if emergency and t.discharge_w else ordinary_reserve)
        if p.owner_ordinary_cap:
            floor = ordinary_reserve if 10 <= ordinary_reserve <= 100 else 100
            if emergency and t.discharge_w:
                floor = max(OWNER_CAPACITY_FLOOR_PCT, p.floor_pct, t.reserve)
        cutoff = b.discharge_cutoff
        native_floor = p.native_discharge_soc and c.discharge_soc is not None and cutoff is not None
        if emergency and cutoff is not None and c.discharge_soc and c.discharge_soc.accepts(cutoff):
            floor = max(floor, cutoff)  # Respect an observed stricter cutoff without writing it.
        if Control.RESERVE in scopes and native_floor:
            requested = c.discharge_soc.below(floor)
            if requested is not None and p.floor_pct <= requested and cutoff < requested:
                return action(Setting.DISCHARGE_SOC, requested, Control.RESERVE)
        if (
            Control.RESERVE in scopes
            and not (native_floor and cutoff >= floor)
            and b.soc <= floor
            and discharge > 0
            and p.self_discharge
            and p.zero_discharge
            and _power_setting_ok(b, Setting.DISCHARGE_W, 0)
        ):
            return action(Setting.DISCHARGE_W, 0, Control.RESERVE)

        # Capacity authority is independently armed. Ending its use closes the
        # ordinary reserve even if ordinary discharge is not armed.
        discharge_scope = Control.CAPACITY if emergency else Control.DISCHARGE
        if Control.CAPACITY in scopes and not emergency and Control.DISCHARGE not in scopes:
            discharge_scope = Control.CAPACITY
        available_charge = p.site_charge_w - sum(
            unit.max_charge_w for unit in s.batteries if unit.key != b.key
        )
        if Control.CHARGE in scopes and charge > max(0, min(p.unit_charge_w, available_charge)):
            safe_cap = (
                c.charge_w.below(max(0, min(p.unit_charge_w, available_charge)))
                if c.charge_w
                else None
            )
            if safe_cap is not None and _power_setting_ok(
                b, Setting.CHARGE_W, safe_cap, solar=True
            ):
                return action(Setting.CHARGE_W, safe_cap, Control.CHARGE)

        can_discharge = discharge_scope in scopes and (
            discharge_scope is not Control.CAPACITY or emergency or b.key in owned_capacity
        )
        restore = (
            owned_stops.get(b.key)
            if Control.RESERVE in scopes and discharge == 0 and s.ev is not EvState.ACTIVE
            else None
        )
        discharge_target = (
            min(t.discharge_w, p.unit_discharge_w, restore if restore is not None else UNIT_LIMIT_W)
            if (can_discharge or restore is not None)
            and (emergency or s.ev is EvState.IDLE)
            and (emergency or discharge_scope is not Control.CAPACITY or restore is not None)
            and b.soc > floor
            and (not native_floor or b.soc > cutoff)
            else 0
        )
        if (
            at_risk
            and not emergency
            and can_discharge
            and discharge_scope is Control.DISCHARGE
            and s.ev is not EvState.ACTIVE
        ):
            # The emergency strategy cannot supply authority to an ordinary scope.
            discharge_target = min(discharge, p.unit_discharge_w) if b.soc > floor else 0
        if emergency and s.ev is EvState.ACTIVE and s.capacity_risk is Risk.WITHIN_TARGET:
            discharge_target = min(discharge_target, discharge)
        if p.owner_ordinary_cap and any(
            unit.key != b.key
            and (
                unit.mode is not WorkMode.SELF
                or (
                    (unit.max_discharge_w != 0 or unit.ac.value > DISCHARGE_STOP_TOLERANCE_W)
                    and (
                        unit.key not in parallel_owners
                        or unit.ac.value > unit.max_discharge_w + DISCHARGE_STOP_TOLERANCE_W
                    )
                )
            )
            for unit in s.batteries
        ):
            discharge_target = 0
        if c.discharge_w is not None:
            discharge_target = c.discharge_w.below(discharge_target) or 0
        present_discharge = sum(unit.max_discharge_w for unit in s.batteries)
        peer_caps = present_discharge - discharge
        available_discharge = p.site_discharge_w - peer_caps
        if can_discharge or restore is not None:
            if c.discharge_w is not None:
                discharge_target = (
                    c.discharge_w.below(min(discharge_target, available_discharge)) or 0
                )
                if b.key in parallel_owners and discharge_target > discharge:
                    # Do not add a cap against headroom already reserved for another battery.
                    discharge_target = (
                        c.discharge_w.below(min(discharge_target, max(discharge, net - peer_caps)))
                        or 0
                    )
            if (
                discharge > discharge_target
                and can_discharge
                and discharge_setting_ok(discharge_target)
                and (
                    discharge_target == 0
                    or discharge - discharge_target >= 100
                    or discharge > min(p.unit_discharge_w, available_discharge)
                    or emergency
                )
            ):
                return action(Setting.DISCHARGE_W, discharge_target, discharge_scope)
            if (
                discharge_target > discharge
                and net > 0
                and (not at_risk or emergency)
                and b.soc >= floor + (3 if discharge == 0 else 1)
                and discharge_setting_ok(discharge_target)
                and (discharge == 0 or discharge_target - discharge >= 100 or emergency)
                and all(
                    unit.mode is WorkMode.SELF and unit.ac.value >= -IDLE_W for unit in s.batteries
                )
                and all(unit.ac.value <= UNIT_LIMIT_W for unit in s.batteries)
                and (
                    all(unit.key == b.key or unit.max_discharge_w == 0 for unit in s.batteries)
                    or (
                        b.key in parallel_owners
                        and all(
                            unit.key == b.key
                            or unit.max_discharge_w == 0
                            or unit.key in parallel_owners
                            for unit in s.batteries
                        )
                    )
                    or p.may_share_p1
                    and all(
                        unit.key == b.key
                        or unit.max_discharge_w == 0
                        or (other := permissions.get(unit.key)) is not None
                        and other.may_share_p1
                        for unit in s.batteries
                    )
                )
            ):
                increases.append(
                    action(
                        Setting.DISCHARGE_W,
                        discharge_target,
                        Control.RESERVE if restore is not None else discharge_scope,
                    )
                )

        if (
            Control.CHARGE not in scopes
            or not t.solar
            or not c.solar_only
            or t.charge_cutoff is None
            or b.charge_cutoff is None
            or c.charge_soc is None
            or not c.charge_soc.accepts(t.charge_cutoff)
            or not b.soc < t.charge_cutoff <= SOLAR_SOC
            or s.solar_w is None
            or not isfinite(s.solar_w)
            or min(-net, s.solar_w) <= 0
            or any(unit.mode is not WorkMode.SELF or unit.ac.value > IDLE_W for unit in s.batteries)
            or any(
                unit.key != b.key
                and unit.max_charge_w > 0
                and (
                    not p.shared_p1
                    or (other := permissions.get(unit.key)) is None
                    or not other.shared_p1
                )
                for unit in s.batteries
            )
        ):
            continue
        requested = min(
            t.charge_w,
            p.unit_charge_w,
            -net,
            s.solar_w,
            available_charge,
        )
        watts = c.charge_w.below(requested) if c.charge_w else None
        if (
            watts is None
            or watts <= 0
            or not _power_setting_ok(b, Setting.CHARGE_W, watts, solar=True)
        ):
            continue
        if b.charge_cutoff != t.charge_cutoff:
            if charge != 0 and _power_setting_ok(b, Setting.CHARGE_W, 0, solar=True):
                return action(Setting.CHARGE_W, 0, Control.CHARGE)
            if charge == 0 and abs(ac) <= IDLE_W:
                return action(Setting.CHARGE_SOC, t.charge_cutoff, Control.CHARGE)
        elif charge != watts and (charge == 0 or abs(charge - watts) >= 100):
            increases.append(action(Setting.CHARGE_W, watts, Control.CHARGE))
    if not increases:
        return None
    first = increases[0]
    if first[0].setting is not Setting.DISCHARGE_W:
        return first
    # Reductions above still take precedence. Stage positive caps in the allocation order.
    rank = {target.key: index for index, target in enumerate(targets)}
    return min(
        (candidate for candidate in increases if candidate[0].setting is Setting.DISCHARGE_W),
        key=lambda candidate: rank[candidate[0].battery],
    )
