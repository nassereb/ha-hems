"""Translate household meter evidence and settings into fleet power goals."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from math import isfinite
from typing import Any

from ..const import BATTERY_MAX_AGE, CAPACITY_PROTECTION, METER_MAX_AGE, OFF_PEAK_TOP_UP, TOP_UP_TARGET
from ..models.battery import DischargeGoal, FleetPower, PowerWindow, Strategy
from ..models.readings import MeterSnapshot, Reading
from ..settings import BatteryPolicy, number_value, off_peak
from .capacity import CapacityAssessment, Risk, quarter_at

_POWER_ALIGNMENT = timedelta(seconds=15)
_SELF_CONSUMPTION_HEADROOM_W = 200


def net_demand(
    now: datetime, grid: Reading[float] | None, ac_power: tuple[Reading[float] | None, ...],
) -> float | None:
    """Signed grid import plus synchronized battery output."""
    if grid is None or not isfinite(grid.value) or not grid.is_fresh(now, METER_MAX_AGE):
        return None
    timestamps = [grid.reported_at.astimezone(UTC)]
    total = grid.value
    for ac in ac_power:
        if ac is None or not isfinite(ac.value) or not ac.is_fresh(now, BATTERY_MAX_AGE):
            return None
        timestamps.append(ac.reported_at.astimezone(UTC))
        total += ac.value
    return total if max(timestamps) - min(timestamps) <= _POWER_ALIGNMENT else None


def discharge_goal(
    now: datetime, meter: MeterSnapshot, capacity: CapacityAssessment | None,
    power: FleetPower, options: Mapping[str, Any], local_tz: tzinfo,
) -> DischargeGoal:
    """Request total discharge from the fleet using synchronized site evidence."""
    risk = capacity.risk if capacity else Risk.WAITING
    grid, counter = meter.power, meter.imported_energy
    if (
        grid is None or not grid.is_fresh(now, METER_MAX_AGE)
        or counter is None or not counter.is_fresh(now, METER_MAX_AGE)
        or capacity is not None and (
            capacity.quarter != quarter_at(now)
            or capacity.evidence is not None
            and not timedelta(0) <= now - capacity.evidence.as_of <= METER_MAX_AGE
        )
    ):
        risk = Risk.STALE
    correction = None
    if capacity is not None and (
        risk is Risk.AT_RISK or risk is Risk.WITHIN_TARGET and power.has_owned_support
    ):
        correction = capacity.projected_reduction_w
    support = bool(options.get(CAPACITY_PROTECTION, True)) and (
        risk in {Risk.AT_RISK, Risk.UNAVOIDABLE} or correction is not None
    )
    hold_soc = None
    if not support and options.get(OFF_PEAK_TOP_UP) is True and off_peak(now, local_tz):
        hold_soc = number_value(options, TOP_UP_TARGET)
    reserves = BatteryPolicy.from_options(options)
    ordinary_reserve = max(reserves.peak_soc_reserve, hold_soc or 0)

    reports = None
    samples = power.all
    if support and grid is not None and grid.is_fresh(now, METER_MAX_AGE):
        aligned = tuple(
            ac for ac in power.available if abs(ac.reported_at - grid.reported_at) <= _POWER_ALIGNMENT
        )
        newest = max((ac.reported_at for ac in aligned), default=grid.reported_at)
        reports = PowerWindow(
            max(newest, grid.reported_at) - _POWER_ALIGNMENT, grid.reported_at + _POWER_ALIGNMENT,
        )
        samples = tuple(ac for ac in aligned if reports.includes(ac))
    elif support:
        samples = ()
    net = net_demand(now, grid, samples)
    watts = budget = 0.0
    if net is None or risk in {Risk.STALE, Risk.METER_CONFLICT}:
        strategy = Strategy.DEGRADED
    elif support:
        strategy = Strategy.CAPACITY
        budget = max(0, net)
        reduction = correction if correction is not None else capacity.required_reduction_w
        if reduction is None or not isfinite(reduction):
            reduction = 0
        watts = net if risk is Risk.UNAVOIDABLE else min(
            net, sum(max(0, ac.value) for ac in samples) + reduction,
        )
    elif net > 0:
        strategy = Strategy.SELF_CONSUMPTION
        watts = budget = net + _SELF_CONSUMPTION_HEADROOM_W
    else:
        strategy = Strategy.SOLAR if net < 0 else Strategy.PRESERVE

    return DischargeGoal(
        watts=max(0, watts), increase_budget_w=budget, strategy=strategy,
        reserve=reserves.emergency_soc_reserve if support else ordinary_reserve,
        ordinary_reserve=ordinary_reserve, allow_partial=support, reports=reports,
        reduce_owned_only=support and risk is Risk.WITHIN_TARGET, hold_until_soc=hold_soc,
    )
