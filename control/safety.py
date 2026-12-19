"""Select one battery setting change that is safe and currently authorized.

Checks fresh fleet readings, reserves, native ranges, permissions and shared
power limits. Returns a proposal and its control scope for the executor to verify.
"""

from collections.abc import Mapping
from math import isfinite

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    IDLE_W,
    SOLAR_SOC,
    SELF_CONSUMPTION_HEADROOM_W,
    UNIT_LIMIT_W,
    Battery,
    FleetSnapshot,
    Proposal,
    Setting,
    Target,
    WorkMode,
    capacity_fleet,
    underlying_net_demand,
)
from ..planning.capacity import Risk
from .permissions import OWNER_CAPACITY_FLOOR_PCT, SOLAR_LIMIT_W, Control, Permission


def _watts_ok(value: float | None) -> bool:
    return value is not None and isfinite(value) and value >= 0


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
    reserved = 0.0
    if capacity_enabled and (s.capacity_risk in _EMERGENCY or s.peak_correction_w is not None):
        s, reserved = capacity_fleet(s)
        eligible = {b.key for b in s.batteries}
        armed = {key: scopes for key, scopes in armed.items() if key in eligible}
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
                at_risk
                or (
                    s.peak_correction_w is not None
                    and s.capacity_risk is Risk.WITHIN_TARGET
                    and b.key in owned_capacity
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
            if Control.RESERVE in scopes and discharge == 0
            else None
        )
        discharge_target = (
            min(t.discharge_w, p.unit_discharge_w, restore if restore is not None else UNIT_LIMIT_W)
            if (can_discharge or restore is not None)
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
        ):
            # The emergency strategy cannot supply authority to an ordinary scope.
            discharge_target = min(discharge, p.unit_discharge_w) if b.soc > floor else 0
        if emergency and s.capacity_risk is Risk.WITHIN_TARGET:
            # Existing peak support may ease off as the forecast recovers.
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
        available_discharge = p.site_discharge_w - reserved - peer_caps
        if can_discharge or restore is not None:
            if c.discharge_w is not None:
                discharge_target = (
                    c.discharge_w.below(min(discharge_target, available_discharge)) or 0
                )
                if b.key in parallel_owners and discharge_target > discharge:
                    # Ordinary discharge has one fleet-wide headroom allowance;
                    # peer caps already reserve part of that budget.
                    headroom = 0 if emergency else SELF_CONSUMPTION_HEADROOM_W
                    discharge_target = (
                        c.discharge_w.below(min(discharge_target, max(discharge, net + headroom - peer_caps)))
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
