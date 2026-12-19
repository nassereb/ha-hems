"""Connect live battery planning to permission and safety checks.

Adds configured capabilities to fresh readings, calculates targets, and selects
the next allowed native setting change. Peak support can isolate unavailable units.
"""

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from ..const import CAPACITY_PROTECTION, METER_MAX_AGE
from ..models.battery import (
    Battery, BatteryPlan, Capabilities, FleetSnapshot, Proposal, SiteLimits, Strategy,
    capacity_fleet,
)
from ..models.readings import Reading
from ..models.state import LiveControlResult
from ..planning.live_battery import LiveBatteryPlanner
from ..planning.capacity import CapacityAssessment, Risk, quarter_at
from ..settings import BatteryPolicy, UnitCaps
from .permissions import OWNER_CAPACITY_FLOOR_PCT, Control, Permission
from .safety import live_stage

if TYPE_CHECKING:
    from .executor import NativeExecutor
    from .top_up import OffPeakTopUp


CAPACITY_RISK = {Risk.AT_RISK, Risk.UNAVOIDABLE}


class LiveControlPipeline:
    """Maintain the live planner and prepare candidates for the native executor.

    Builds fleet snapshots and applies current permissions again before dispatch,
    so a queued plan cannot bypass a changed setting or active top-up handoff.
    """

    def __init__(
        self,
        *,
        local_tz: tzinfo,
        options: Callable[[], Mapping[str, Any]],
        permissions: Mapping[str, Permission],
    ) -> None:
        self._options = options
        self._permissions = permissions
        self._policy = LiveBatteryPlanner(
            local_tz=local_tz
        )
        self.plan: BatteryPlan | None = None

    def observe(
        self,
        frame: FleetSnapshot | None,
        executor: NativeExecutor,
        top_up: OffPeakTopUp,
    ) -> LiveControlResult:
        if executor.active:
            if frame is None:
                raise ValueError("Armed live control requires a fresh frame")
            capacity_enabled = self.capacity_control_enabled(executor)
            emergency = capacity_enabled and (
                frame.capacity_risk in CAPACITY_RISK or frame.peak_correction_w is not None
            )
            plan_frame = frame
            if emergency and (key := getattr(top_up, "owned_battery_key", None)) is not None:
                plan_frame = replace(frame, capacity_excluded=frame.capacity_excluded | {key})
            capacity_keys = (
                {b.key for b in capacity_fleet(plan_frame)[0].batteries} if emergency else None
            )
            self._configure_live(executor, emergency=emergency, capacity_keys=capacity_keys)
            if not capacity_enabled and frame.capacity_risk in CAPACITY_RISK:
                frame = plan_frame = replace(frame, capacity_risk=Risk.WAITING)
            # Set the plan before observe: the executor synchronously calls candidate().
            self.plan = self._policy.observe(plan_frame)
            executor.observe(
                frame,
                temporary_charge_limit=top_up.temporary_charge_limit,
                temporary_manual_battery=top_up.temporary_manual_battery,
            )
        else:
            self.plan = None
        return LiveControlResult(
            armed=executor.active,
            plan=self.plan,
            authorized_discharge_w=min(
                sum(
                    self._permissions[key].unit_discharge_w
                    for key, scopes in executor.armed.items()
                    if scopes & {Control.CAPACITY, Control.DISCHARGE, Control.RESERVE}
                    and self._permissions[key].self_discharge
                ),
                self._site_limit("site_discharge_w") or 0,
            ),
        )

    def owner_discharge_active(self, executor: NativeExecutor) -> bool:
        return any(
            self._permissions[key].owner_ordinary_cap
            for key, scopes in executor.armed.items()
            if scopes & {Control.DISCHARGE, Control.CAPACITY}
        )

    def capacity_control_enabled(self, executor: NativeExecutor) -> bool:
        return bool(
            self._options().get(CAPACITY_PROTECTION, True)
            and any(Control.CAPACITY in scopes for scopes in executor.armed.values())
        )

    def _site_limit(self, attr: str) -> int | None:
        # Every nonzero attestation is an installation ceiling; take the most restrictive.
        return min(
            (value for p in self._permissions.values() if (value := getattr(p, attr))),
            default=None,
        )

    def _configure_live(
        self, executor: NativeExecutor, *, emergency: bool, capacity_keys: set[str] | None = None,
    ) -> None:
        armed = [self._permissions[key] for key in executor.armed
                 if capacity_keys is None or key in capacity_keys]
        self._policy.configure_site(
            SiteLimits(
                self._site_limit("site_discharge_w"),
                self._site_limit("site_charge_w"),
                bool(armed)
                and (
                    all(p.may_share_p1 for p in armed) or all(p.may_parallel_owner for p in armed)
                ),
            )
        )
        policy = BatteryPolicy.from_options(self._options())
        discharge_scopes = {Control.CAPACITY} if emergency else {Control.DISCHARGE, Control.RESERVE}
        self._policy.configure(
            replace(
                policy,
                unit_caps={
                    key: UnitCaps(
                        charge_w=p.unit_charge_w if Control.CHARGE in scopes else 0,
                        discharge_w=p.unit_discharge_w if scopes & discharge_scopes else 0,
                    )
                    for key, p in self._permissions.items()
                    for scopes in (executor.armed.get(key, frozenset()),)
                },
            )
        )

    def frame(
        self,
        *,
        now: datetime,
        capacity: CapacityAssessment | None,
        grid: Reading[float] | None,
        counter: Reading[float] | None,
        fleet: tuple[Battery, ...],
        pv: Reading[float] | None,
        executor: NativeExecutor,
    ) -> FleetSnapshot:
        risk = capacity.risk if capacity else Risk.WAITING
        if not grid or not counter:
            risk = Risk.STALE
        elif capacity and (
            capacity.quarter != quarter_at(now)
            or capacity.evidence is not None
            and not timedelta(0) <= now - capacity.evidence.as_of <= METER_MAX_AGE
        ):
            risk = Risk.STALE
        prepared = []
        for unit in fleet:
            proof = self._permissions.get(unit.key, Permission())
            prepared.append(
                replace(
                    unit,
                    capabilities=replace(
                        unit.capabilities,
                        manufacturer_floor=(
                            None if proof.owner_ordinary_cap else proof.floor_pct or None
                        ),
                        owner_capacity_floor=(
                            OWNER_CAPACITY_FLOOR_PCT
                            if proof.owner_ordinary_cap and proof.allows(Control.CAPACITY)
                            else None
                        ),
                        self_limits=proof.self_discharge or proof.self_solar or proof.safe_return,
                        zero_discharge=proof.zero_discharge,
                        zero_charge=proof.zero_charge,
                        limits_across_modes=proof.safe_return,
                        safe_self_transition=proof.safe_return,
                        solar_only=proof.self_solar,
                        native_soc_limits=proof.native_discharge_soc or proof.native_charge_soc,
                    ),
                )
            )
        peak_correction = None
        present = {unit.key for unit in prepared}
        prepared.extend(Battery(key=key, capabilities=Capabilities())
                        for key in self._permissions if key not in present)
        if (
            capacity is not None
            and self.capacity_control_enabled(executor)
            and (
                risk is Risk.AT_RISK
                or (risk is Risk.WITHIN_TARGET and executor.owned_capacity)
            )
        ):
            peak_correction = capacity.projected_reduction_w
        return FleetSnapshot(
            now=now,
            batteries=tuple(prepared),
            grid=grid,
            solar_w=pv.value if pv else None,
            capacity_risk=risk,
            reduction_w=capacity.required_reduction_w if capacity else None,
            peak_correction_w=peak_correction,
        )

    def candidate(
        self,
        frame: FleetSnapshot,
        executor: NativeExecutor,
        *,
        top_up_engaged: bool,
        top_up_battery: str | None = None,
    ) -> tuple[Proposal, Control] | None:
        # Fresh states feed the same gate again after the journal write.
        capacity_enabled = self.capacity_control_enabled(executor)
        if top_up_engaged:
            if not capacity_enabled or top_up_battery is None or not (
                frame.capacity_risk in CAPACITY_RISK or frame.peak_correction_w is not None
            ):
                return None
            frame = replace(frame, capacity_excluded=frame.capacity_excluded | {top_up_battery})
        permissions = {
            key: replace(
                p,
                site_discharge_w=min(p.site_discharge_w, self._site_limit("site_discharge_w") or 0),
                site_charge_w=min(p.site_charge_w, self._site_limit("site_charge_w") or 0),
            )
            for key, p in self._permissions.items()
        }
        policy = BatteryPolicy.from_options(self._options())
        targets = self.plan.targets if self.plan else ()
        if self.plan and self.plan.strategy is Strategy.CAPACITY:
            targets = tuple(replace(t, reserve=max(t.reserve, policy.emergency_soc_reserve))
                            for t in targets)
        if self.plan and self.plan.strategy is Strategy.CAPACITY and not capacity_enabled:
            # A queued peak plan must not become ordinary discharge authority.
            targets = tuple(replace(t, discharge_w=0) for t in targets)
        return live_stage(
            frame,
            targets,
            permissions,
            executor.armed,
            executor.owned_stops,
            executor.owned_capacity,
            ordinary_reserve=policy.peak_soc_reserve,
            capacity_enabled=capacity_enabled,
        )
