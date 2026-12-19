"""Build fresh fleet decisions for native discharge control."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any

from ..const import CAPACITY_PROTECTION, METER_MAX_AGE, OFF_PEAK_TOP_UP, TOP_UP_TARGET
from ..models.battery import Battery, BatteryPlan, Capabilities, FleetSnapshot, Proposal
from ..models.readings import Reading
from ..models.state import LiveControlResult
from ..planning.capacity import CapacityAssessment, Risk, quarter_at
from ..planning.live_battery import PEAK_RISK, evaluate_discharge
from ..settings import BatteryPolicy, DischargeLimits, number_value, off_peak

if TYPE_CHECKING:
    from .executor import NativeExecutor
    from .top_up import OffPeakTopUp


class LiveControlPipeline:
    """Apply the same discharge policy on observation and immediately before writes."""

    def __init__(
        self, *, options: Callable[[], Mapping[str, Any]], local_tz: tzinfo,
        battery_keys: Iterable[str] = (),
    ) -> None:
        self._options = options
        self._local_tz = local_tz
        self._battery_keys = tuple(battery_keys)
        self.plan: BatteryPlan | None = None

    def observe(
        self,
        frame: FleetSnapshot | None,
        executor: NativeExecutor,
        top_up: OffPeakTopUp,
    ) -> LiveControlResult:
        options = self._options()
        limits = DischargeLimits.from_options(options)
        self.plan = None
        if executor.active and frame is not None:
            frame, peak = self._planning_frame(frame, executor, top_up.owned_battery_key)
            self.plan, _ = self._evaluate(frame, executor, options, limits, peak=peak)
            executor.observe(
                frame,
                temporary_charge_limit=top_up.temporary_charge_limit,
                temporary_manual_battery=top_up.temporary_manual_battery,
            )
        return LiveControlResult(
            armed=executor.active,
            plan=self.plan if executor.active else None,
            authorized_discharge_w=min(
                sum(limits.unit_limit(key) for key in executor.armed), limits.site_w
            ),
        )

    def capacity_control_enabled(self, executor: NativeExecutor) -> bool:
        return bool(executor.active and self._options().get(CAPACITY_PROTECTION, True))

    def _planning_frame(
        self, frame: FleetSnapshot, executor: NativeExecutor, top_up_battery: str | None,
    ) -> tuple[FleetSnapshot, bool]:
        peak = self.capacity_control_enabled(executor) and (
            frame.capacity_risk in PEAK_RISK or frame.peak_correction_w is not None
        )
        if peak and top_up_battery is not None:
            frame = replace(frame, capacity_excluded=frame.capacity_excluded | {top_up_battery})
        return frame, peak

    def _evaluate(
        self, frame: FleetSnapshot, executor: NativeExecutor,
        options: Mapping[str, Any], limits: DischargeLimits, *, peak: bool,
    ) -> tuple[BatteryPlan, Proposal | None]:
        target = None
        if options.get(OFF_PEAK_TOP_UP) is True and off_peak(frame.now, self._local_tz):
            target = number_value(options, TOP_UP_TARGET)
        return evaluate_discharge(
            frame, executor.armed, limits, BatteryPolicy.from_options(options),
            peak=peak, top_up_target=target, owned_capacity=executor.owned_capacity,
        )

    def frame(
        self,
        *,
        now: datetime,
        capacity: CapacityAssessment | None,
        grid: Reading[float] | None,
        counter: Reading[float] | None,
        fleet: tuple[Battery, ...],
        executor: NativeExecutor,
    ) -> FleetSnapshot:
        risk = capacity.risk if capacity else Risk.WAITING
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
            risk is Risk.AT_RISK
            or risk is Risk.WITHIN_TARGET and executor.owned_capacity
        ):
            correction = capacity.projected_reduction_w
        present = {unit.key for unit in fleet}
        missing = tuple(
            Battery(key=key, capabilities=Capabilities())
            for key in self._battery_keys if key not in present
        )
        return FleetSnapshot(
            now=now,
            batteries=fleet + missing,
            grid=grid,
            capacity_risk=risk,
            reduction_w=capacity.required_reduction_w if capacity else None,
            peak_correction_w=correction,
        )

    def candidate(
        self,
        frame: FleetSnapshot,
        executor: NativeExecutor,
        *,
        top_up_engaged: bool,
        top_up_battery: str | None = None,
    ) -> tuple[Proposal, bool] | None:
        frame, peak = self._planning_frame(frame, executor, top_up_battery)
        if top_up_engaged and (not peak or top_up_battery is None):
            return None
        options = self._options()
        limits = DischargeLimits.from_options(options)
        _, proposal = self._evaluate(frame, executor, options, limits, peak=peak)
        return (proposal, peak) if proposal is not None else None
