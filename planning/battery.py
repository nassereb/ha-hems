"""Battery calculations and history for real control."""

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from math import isfinite

from ..models.battery import (
    FLEET_LIMIT_W,
    GRID_SOC,
    IDLE_W,
    SOLAR_SOC,
    SELF_CONSUMPTION_HEADROOM_W,
    UNIT_LIMIT_W,
    Battery,
    BatteryPlan,
    FleetSnapshot,
    NativeRange,
    SiteLimits,
    Strategy,
    Target,
    WorkMode,
    underlying_net_demand,
)
from .capacity import Risk
from ..const import METER_MAX_AGE
from ..settings import BatteryPolicy, UnitCaps

_THRESHOLD_HOLD = timedelta(seconds=20)
_HEADROOM_W = 100
_RISK = {Risk.AT_RISK, Risk.UNAVOIDABLE}
WINTER_PROFILE = "winter_profile"
DEFAULT_WINTER = tuple(
    (time(h), reserve) for h, reserve in ((0, 20), (6, 70), (16, 50), (19, 35), (21, 20))
)
type ReserveSchedule = tuple[tuple[time, int], ...]


def parse_winter_profile(raw: Mapping[str, str | float] | None) -> ReserveSchedule:
    """Validate five ordered local periods. The final period wraps over midnight."""
    if raw is None:
        return DEFAULT_WINTER
    result: list[tuple[time, int]] = []
    for i in range(1, len(DEFAULT_WINTER) + 1):
        start = time.fromisoformat(str(raw[f"start_{i}"]))
        pct = float(raw[f"reserve_{i}"])
        if start.tzinfo is not None or not 10 <= pct <= 100 or not pct.is_integer():
            raise ValueError("Invalid local start or reserve")
        if result and start <= result[-1][0]:
            raise ValueError("Reserve start times must be strictly increasing")
        result.append((start, int(pct)))
    return tuple(result)


def winter_reserve(
    now: datetime, local_tz: tzinfo, schedule: ReserveSchedule = DEFAULT_WINTER
) -> int:
    """Use local wall-clock periods, including repeated DST hours."""
    wall = now.astimezone(local_tz).time()
    return next((pct for start, pct in reversed(schedule) if start <= wall), schedule[-1][1])


def _cap(
    request: float, limit: NativeRange | None, *, maximum: int = UNIT_LIMIT_W
) -> int:
    return (limit.below(min(request, maximum)) or 0) if limit is not None else 0


def _valid_soc(battery: Battery) -> bool:
    return battery.soc is not None and 0 <= battery.soc <= 100


def _ready(battery: Battery) -> bool:
    return (
        _valid_soc(battery)
        and battery.mode is not None
        and all(
            value is not None and isfinite(value) and value >= 0
            for value in (battery.max_charge_w, battery.max_discharge_w)
        )
    )


def _discharge_cutoff(battery: Battery, reserve: int) -> int | None:
    c = battery.capabilities
    if not c.native_soc_limits or c.discharge_soc is None:
        return None
    # A larger reserve (e.g. 70%) is an HA eligibility gate, not a 70% register write.
    found = c.discharge_soc.below(reserve)
    return found if found is not None and found >= (c.effective_floor or 0) else None


class _BatteryPlanner(ABC):
    """Shared reserve, demand, dwell, and allocation calculations for explicit planners."""

    unit_charge_limit_w: int
    fleet_charge_limit_w: int

    def __init__(
        self,
        *,
        local_tz: tzinfo,
        site: SiteLimits = SiteLimits(),
        reserve_schedule: ReserveSchedule = DEFAULT_WINTER,
        policy: BatteryPolicy = BatteryPolicy(),
    ) -> None:
        self._local_tz = local_tz
        self._site = site
        self._reserve_schedule = reserve_schedule
        self._policy = policy
        self.winter_preservation = True
        self._ordinary = False
        self._threshold_since: datetime | None = None
        self._last_grid_report: datetime | None = None
        self._last_now: datetime | None = None
        self._prior: tuple[Target, ...] = ()

    def configure(self, policy: BatteryPolicy) -> None:
        """Apply policy settings without losing native reconciliation history."""
        if (
            policy.discharge_threshold_w != self._policy.discharge_threshold_w
            or policy.discharge_hysteresis_w != self._policy.discharge_hysteresis_w
        ):
            self._ordinary = False
            self._threshold_since = self._last_grid_report = None
        self._policy = policy

    def configure_site(self, site: SiteLimits) -> None:
        self._site = site

    def observe(self, snapshot: FleetSnapshot) -> BatteryPlan:
        """Return targets and blockers using the concrete planner's rules."""
        s = snapshot
        if s.now.utcoffset() is None:
            raise ValueError("Battery observations require a timezone-aware clock")
        s = replace(
            s,
            now=s.now.astimezone(UTC),
            off_peak_until=s.off_peak_until
            if s.off_peak_until and s.off_peak_until.utcoffset() is not None
            else None,
        )
        if self._last_now is not None and s.now < self._last_now:
            winter_preservation = self.winter_preservation
            self.__init__(
                local_tz=self._local_tz,
                site=self._site,
                reserve_schedule=self._reserve_schedule,
                policy=self._policy,
            )
            self.winter_preservation = winter_preservation
        self._last_now = s.now
        if not s.batteries:
            return BatteryPlan(Strategy.NOT_CONFIGURED)
        net = underlying_net_demand(s)
        reserve = (
            winter_reserve(s.now, self._local_tz, self._reserve_schedule)
            if self.winter_preservation
            else 0
        )
        correction = s.peak_correction_w
        emergency = s.capacity_risk in _RISK or correction is not None
        lease_active = any(b.grid_lease is not None for b in s.batteries)
        ready = net is not None and all(_ready(b) for b in s.batteries)
        self._track_demand(s, net if ready and not emergency else None)
        targets = tuple(
            Target(
                b.key,
                max(reserve, b.capabilities.effective_floor or 0),
                discharge_cutoff=_discharge_cutoff(
                    b, max(reserve, b.capabilities.effective_floor or 0)
                ),
            )
            for b in s.batteries
        )
        blockers: set[str] = set()
        if not ready:
            strategy = Strategy.DEGRADED
            blockers.add("unavailable_or_unaligned_battery_data")
        elif self._opposing_actual(s):
            strategy = Strategy.DEGRADED
            blockers.add("opposing_battery_flows")
        elif self._over_power(s):
            strategy = Strategy.DEGRADED
            blockers.add("observed_ac_limit_exceeded")
        elif emergency:
            strategy = Strategy.CAPACITY
            if not lease_active and net > 0:
                # Reduction is incremental to the current import forecast, not an absolute setpoint.
                active_discharge = sum(max(0.0, b.ac.value) for b in s.batteries)
                required = (
                    s.reduction_w if s.reduction_w is not None and isfinite(s.reduction_w) else 0
                )
                if correction is not None:
                    required = correction
                demand = (
                    net
                    if s.capacity_risk is Risk.UNAVOIDABLE
                    else min(net, active_discharge + required)
                )
                targets = self._allocate(s, targets, demand, discharge=True, emergency=True)
        elif s.capacity_risk in {Risk.STALE, Risk.METER_CONFLICT}:
            strategy = Strategy.DEGRADED
            blockers.add("capacity_inputs_unreliable")
        elif (
            net < -(150 if any(t.solar for t in self._prior) else 200)
            and s.solar_w is not None
            and isfinite(s.solar_w)
            and s.solar_w > _HEADROOM_W
        ):
            strategy = Strategy.SOLAR
            targets = self._allocate(s, targets, min(-net, s.solar_w) - _HEADROOM_W)
        elif self._ordinary:
            strategy = Strategy.SELF_CONSUMPTION
            targets = self._allocate(
                s, targets, net + SELF_CONSUMPTION_HEADROOM_W if net > 0 else 0,
                discharge=True,
            )
        else:
            strategy = Strategy.PRESERVE

        if self._site.discharge_w is None or self._site.charge_w is None:
            blockers.add("installation_limits_unverified")
        if not self._site.shared_p1 and len(s.batteries) > 1:
            blockers.add("shared_p1_coordination_unverified")
        if any(
            b.mode in {WorkMode.MANUAL, WorkMode.TRADE}
            and b.grid_lease is None
            and not b.capabilities.safe_self_transition
            for b in s.batteries
        ):
            blockers.add("external_native_mode_not_reconciled")
        self._prior = targets
        return BatteryPlan(
            strategy, net, reserve, targets, (), tuple(sorted(blockers))
        )

    @abstractmethod
    def _allocation_order(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *, discharge: bool,
    ) -> tuple[set[str], list[tuple[Battery, Target]]]:
        """Choose the allocation history and battery preference order."""

    @abstractmethod
    def _allocation_result(
        self, targets: tuple[Target, ...], ordered: list[tuple[Battery, Target]],
        result: dict[str, Target], *, discharge: bool,
    ) -> tuple[Target, ...]:
        """Choose the target order exposed to the next planning/control stage."""

    @staticmethod
    def _opposing_actual(s: FleetSnapshot) -> bool:
        ac = [b.ac.value for b in s.batteries if b.ac is not None]
        return any(w > IDLE_W for w in ac) and any(w < -IDLE_W for w in ac)

    def _over_power(self, s: FleetSnapshot) -> bool:
        ac = [b.ac.value for b in s.batteries if b.ac is not None]
        charge, discharge = self._site.charge_w, self._site.discharge_w
        charge_limit = self.unit_charge_limit_w
        site_charge_limit = self.fleet_charge_limit_w
        return (
            any(w > UNIT_LIMIT_W or w < -charge_limit for w in ac)
            or sum(max(0, -w) for w in ac)
            > min(site_charge_limit, charge if charge is not None else site_charge_limit)
            or sum(max(0, w) for w in ac)
            > min(FLEET_LIMIT_W, discharge if discharge is not None else FLEET_LIMIT_W)
        )

    def _track_demand(self, s: FleetSnapshot, net: float | None) -> None:
        """Apply the configured demand threshold and buffer on new meter reports."""
        if net is None:
            self._ordinary = False
            self._threshold_since = self._last_grid_report = None
            return
        stamp = s.grid.reported_at.astimezone(UTC)
        previous = self._last_grid_report
        if previous is not None and stamp <= previous:
            return
        if previous is not None and stamp - previous > METER_MAX_AGE:
            self._ordinary = False
            self._threshold_since = None
        self._last_grid_report = stamp
        center = self._policy.discharge_threshold_w
        hysteresis = self._policy.discharge_hysteresis_w
        qualifies = net <= center - hysteresis if self._ordinary else net >= center + hysteresis
        if not qualifies:
            self._threshold_since = None
            return
        if self._threshold_since is None:
            self._threshold_since = stamp
        elif stamp - self._threshold_since >= _THRESHOLD_HOLD:
            self._ordinary = not self._ordinary
            self._threshold_since = None

    def _allocate(
        self,
        s: FleetSnapshot,
        targets: tuple[Target, ...],
        requested: float,
        *,
        discharge: bool = False,
        emergency: bool = False,
    ) -> tuple[Target, ...]:
        site_cap = self._site.discharge_w if discharge else self._site.charge_w
        site_max = FLEET_LIMIT_W if discharge else self.fleet_charge_limit_w
        remaining = max(
            0.0, min(requested, site_max, site_cap if site_cap is not None else site_max)
        )
        previous, ordered = self._allocation_order(s, targets, discharge=discharge)
        result = {t.key: t for t in targets}
        active = 0
        for battery, target in ordered:
            c = battery.capabilities
            reserve = target.reserve
            if emergency:
                minimum = c.effective_floor
                if minimum is None:
                    minimum = c.owner_capacity_floor
                reserve = max(
                    self._policy.emergency_soc_reserve,
                    minimum if minimum is not None else reserve,
                )
            caps = self._policy.unit_caps.get(battery.key, UnitCaps())
            if discharge:
                cutoff = _discharge_cutoff(battery, reserve)
                # Treat the entry margin as a policy guard, not a forced discharge target.
                margin = 0 if emergency or battery.key in previous else 2
                if battery.soc <= reserve + margin:
                    continue
                limit = c.discharge_w
            else:
                # Model 80% unless firmware has independently proven solar-only behavior.
                ceiling = min(
                    self._policy.solar_soc_target, SOLAR_SOC if c.solar_only else GRID_SOC
                )
                if battery.soc >= ceiling:
                    continue
                limit = c.charge_w
            if not self._site.shared_p1 and active:
                continue
            request = min(remaining, caps.discharge_w if discharge else caps.charge_w)
            watts = _cap(
                request, limit,
                maximum=UNIT_LIMIT_W if discharge else self.unit_charge_limit_w,
            )
            if watts <= 0:
                continue
            if discharge:
                result[battery.key] = replace(
                    target, reserve=reserve, discharge_cutoff=cutoff, discharge_w=watts
                )
            else:
                result[battery.key] = replace(
                    target, charge_w=watts, solar=True, charge_cutoff=ceiling
                )
            remaining -= watts
            active += 1
        return self._allocation_result(targets, ordered, result, discharge=discharge)
