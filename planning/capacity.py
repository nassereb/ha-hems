"""Forecast imported energy against a fixed quarter-hour power target.

Combines meter energy and power readings, accounting for reporting delays and
conflicting sources. Supplies risk and reduction estimates to battery planning.
"""

from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from itertools import pairwise
from math import isfinite

from ..const import METER_MAX_AGE
from ..models.readings import MeterSnapshot, Reading

QUARTER = timedelta(minutes=15)
_QUARTER_HOURS = 0.25
_METER_RESET_GUARD = timedelta(seconds=10)
_COUNTER_RESOLUTION_WH = 1.0  # Observed HomeWizard resolution; used as an error allowance.
_DEMAND_ERROR_WH = 1.0
_CROSS_CHECK_WH = 5.0
_POWER_WINDOW = timedelta(seconds=30)
_MIN_POWER_COVERAGE_S = 10.0
_LATENCY_S = 40.0  # Allow for meter reporting, HA processing and battery response time.


class Risk(StrEnum):
    """Quarter-hour forecast status, including missing or conflicting evidence."""

    WAITING = "waiting"
    STALE = "stale"
    METER_CONFLICT = "meter_conflict"
    WITHIN_TARGET = "within_target"
    AT_RISK = "at_risk"
    UNAVOIDABLE = "unavoidable"


class EnergySource(StrEnum):
    """Meter measurement that supplies the quarter's imported-energy estimate."""

    COUNTER = "import_counter"
    NATIVE = "native_demand"


@dataclass(frozen=True, slots=True)
class Quarter:
    """One fixed fifteen-minute import window, identified by its UTC start."""

    start: datetime

    @property
    def end(self) -> datetime:
        return self.start + QUARTER


def quarter_at(now: datetime) -> Quarter:
    """Use UTC keys so the two Brussels fall-back hours are distinct."""
    now = _utc(now)
    return Quarter(now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0))


@dataclass(frozen=True, slots=True)
class EnergyEvidence:
    """Lower and upper imported-energy estimates at a source-report time.

    The bounds preserve uncertainty before projecting import since that report.
    """

    low_wh: float
    high_wh: float
    as_of: datetime
    source: EnergySource

    @property
    def estimate_wh(self) -> float:
        return (self.low_wh + self.high_wh) / 2


@dataclass(frozen=True, slots=True)
class CapacityAssessment:
    """A quarter's energy evidence, forecast, remaining budget and required reduction.

    The planner uses its risk and power estimates; sensors expose the same result.
    """

    quarter: Quarter
    target_w: float
    elapsed_s: float
    remaining_s: float
    budget_wh: float
    monthly_peak_w: float | None
    risk: Risk
    evidence: EnergyEvidence | None = None
    elapsed_average_w: float | None = None
    predicted_final_w: float | None = None
    remaining_budget_wh: float | None = None
    remaining_allowed_average_w: float | None = None
    required_reduction_w: float | None = None

    @property
    def quarter_demand_so_far_w(self) -> float | None:
        """Consumption so far normalized to the full 15-minute window."""
        return self.evidence.estimate_wh / _QUARTER_HOURS if self.evidence is not None else None

    @property
    def projected_reduction_w(self) -> float | None:
        """Signed change in import needed over the controllable part of the quarter."""
        if self.predicted_final_w is None or self.remaining_s <= 0:
            return None
        tail_s = max(0.0, self.remaining_s - _LATENCY_S)
        return (
            (self.predicted_final_w - self.target_w)
            * _QUARTER_HOURS
            * 3600
            / (tail_s or self.remaining_s)
        )


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Capacity observations require timezone-aware timestamps")
    return value.astimezone(UTC)


def _recent(
    reading: Reading[float] | None, now: datetime, *, signed: bool = False
) -> Reading[float] | None:
    if (
        reading is None
        or reading.reported_at.utcoffset() is None
        or not isfinite(reading.value)
        or (not signed and reading.value < 0)
    ):
        return None
    reading = Reading(reading.value, _utc(reading.reported_at))
    return reading if reading.is_fresh(now, METER_MAX_AGE) else None


class CapacityEngine:
    """Track quarter-hour import and update its forecast as meter readings arrive.

    Retains counter readings around the quarter boundary and recent power history
    to account for timing uncertainty without counting repeated reports twice.
    """

    def __init__(self, *, target_w: float, local_tz: tzinfo) -> None:
        self.configure_target(target_w)
        self._local_tz = local_tz
        self._last_now: datetime | None = None
        self._quarter: Quarter | None = None
        self._counter: Reading[float] | None = None
        self._boundary: tuple[float, float] | None = None
        self._native_latest: EnergyEvidence | None = None
        self._native_invalid = False
        self._power: deque[Reading[float]] = deque()

    def configure_target(self, target_w: float) -> None:
        """Adjust the quarter-hour target without discarding measured quarter energy."""
        if not isfinite(target_w) or target_w <= 0:
            raise ValueError("Capacity target must be finite and positive")
        self._target_w = target_w

    def observe(self, now: datetime, meter: MeterSnapshot) -> CapacityAssessment:
        """Ingest readings and recalculate; repeated samples are not new observations."""
        now = _utc(now)
        if self._last_now is not None and now < self._last_now:
            # A clock correction invalidates ordering, but a fresh native sample may re-anchor.
            self._counter = None
            self._boundary = None
            self._native_latest = None
            self._native_invalid = False
            self._power.clear()
        self._last_now = now
        quarter = quarter_at(now)
        if quarter != self._quarter:
            self._quarter = quarter
            self._boundary = None
            self._native_latest = None
            self._native_invalid = False

        power = _recent(meter.power, now, signed=True)
        counter = _recent(meter.imported_energy, now)
        demand = _recent(meter.native_demand, now)
        monthly = _recent(meter.monthly_peak, now)
        counter_evidence = self._observe_counter(quarter, counter)
        sustained = self._sustained_power(now, power)
        native_evidence = self._observe_native(quarter, demand)
        evidence = counter_evidence or native_evidence
        conflict = self._native_invalid or (
            counter_evidence is not None
            and native_evidence is not None
            and _disagree(
                counter_evidence,
                native_evidence,
                self._gap_power(min(counter_evidence.as_of, native_evidence.as_of)),
            )
        )

        monthly_w = None
        if monthly is not None:
            local = now.astimezone(self._local_tz)
            month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            if monthly.reported_at >= _utc(month_start) + _METER_RESET_GUARD:
                monthly_w = monthly.value
        return _assess(
            quarter,
            now,
            self._target_w,
            monthly_w,
            power,
            sustained,
            evidence,
            observed_gap_w=self._gap_power(evidence.as_of) if evidence is not None else 0.0,
            conflict=conflict,
            has_energy_feed=counter is not None or demand is not None,
        )

    def _observe_counter(
        self, quarter: Quarter, sample: Reading[float] | None
    ) -> EnergyEvidence | None:
        if sample is None:
            return None
        previous = self._counter
        if previous is not None and sample.reported_at < previous.reported_at:
            return None
        if previous is None or sample.reported_at > previous.reported_at:
            self._counter = sample
            if previous is not None and sample.value < previous.value:
                self._boundary = None  # Meter reset/replaced. Never splice counters.
            elif sample.reported_at == quarter.start:
                self._boundary = (sample.value, sample.value)
            elif (
                previous is not None
                and previous.reported_at < quarter.start < sample.reported_at
                and sample.reported_at - previous.reported_at <= METER_MAX_AGE
            ):
                # Import between the two receipts belongs to either quarter. Do not guess its split.
                self._boundary = (previous.value, sample.value)

        # HA could still be displaying the previous quarter's last report.
        if self._boundary is None or sample.reported_at < quarter.start:
            return None
        origin_min, origin_max = self._boundary
        return EnergyEvidence(
            max(0.0, sample.value - origin_max - _COUNTER_RESOLUTION_WH),
            max(0.0, sample.value - origin_min + _COUNTER_RESOLUTION_WH),
            sample.reported_at,
            EnergySource.COUNTER,
        )

    def _observe_native(
        self, quarter: Quarter, demand: Reading[float] | None
    ) -> EnergyEvidence | None:
        if demand is None or demand.reported_at < quarter.start + _METER_RESET_GUARD:
            return None
        # Only map a native demand sensor with verified full-15-minute normalization.
        energy = demand.value * _QUARTER_HOURS
        sample = EnergyEvidence(
            max(0.0, energy - _DEMAND_ERROR_WH),
            energy + _DEMAND_ERROR_WH,
            demand.reported_at,
            EnergySource.NATIVE,
        )
        previous = self._native_latest
        if previous is not None:
            if sample.as_of < previous.as_of:
                return None
            if sample.high_wh < previous.low_wh:
                self._native_invalid = True  # Import-only demand cannot fall within a quarter.
                return None
        self._native_latest = sample
        return sample

    def _sustained_power(self, now: datetime, power: Reading[float] | None) -> float | None:
        """Use a time-weighted median, capped by latest import to reflect drops."""
        if power is None:
            self._power.clear()
            return None
        samples = self._power
        if not samples or power.reported_at > samples[-1].reported_at:
            if samples and power.reported_at - samples[-1].reported_at > METER_MAX_AGE:
                samples.clear()
            samples.append(power)
        cutoff = now - _POWER_WINDOW
        while len(samples) > 1 and samples[1].reported_at <= cutoff:
            samples.popleft()
        if len(samples) < 2:
            return None

        weighted: list[tuple[float, float]] = []
        for earlier, later in pairwise([*samples, Reading(0.0, now)]):
            start = max(earlier.reported_at, cutoff)
            end = min(later.reported_at, earlier.reported_at + METER_MAX_AGE)
            if end > start:
                weighted.append((max(0.0, earlier.value), (end - start).total_seconds()))
        total_s = sum(duration for _, duration in weighted)
        if total_s < _MIN_POWER_COVERAGE_S:
            return None
        half = total_s / 2
        for watts, seconds in sorted(weighted):
            half -= seconds
            if half < 0:
                return min(watts, max(0.0, power.value))
        return None

    def _gap_power(self, since: datetime) -> float:
        """Bound extrapolation using import seen during the meter-report gap."""
        watts = 0.0
        for sample in reversed(self._power):
            if sample.reported_at + METER_MAX_AGE < since:
                break
            watts = max(watts, sample.value)
            if sample.reported_at <= since:
                break
        return watts


def _disagree(counter: EnergyEvidence, native: EnergyEvidence, observed_gap_w: float) -> bool:
    gap_s = abs((counter.as_of - native.as_of).total_seconds())
    # A user policy target is not evidence that the site actually imported at that rate.
    tolerance_wh = _CROSS_CHECK_WH + observed_gap_w * gap_s / 3600
    return max(counter.low_wh - native.high_wh, native.low_wh - counter.high_wh) > tolerance_wh


def _assess(
    quarter: Quarter,
    now: datetime,
    target_w: float,
    monthly_w: float | None,
    power: Reading[float] | None,
    sustained_w: float | None,
    evidence: EnergyEvidence | None,
    *,
    observed_gap_w: float,
    conflict: bool,
    has_energy_feed: bool,
) -> CapacityAssessment:
    elapsed = (now - quarter.start).total_seconds()
    remaining = (quarter.end - now).total_seconds()
    budget = target_w * _QUARTER_HOURS
    common = (quarter, target_w, elapsed, remaining, budget, monthly_w)
    if conflict:
        return CapacityAssessment(*common, Risk.METER_CONFLICT)
    if evidence is None:
        risk = Risk.WAITING if power is not None and has_energy_feed else Risk.STALE
        return CapacityAssessment(*common, risk)
    observed_wh = evidence.estimate_wh
    age = (now - evidence.as_of).total_seconds()
    since_start = (evidence.as_of - quarter.start).total_seconds()
    elapsed_average = observed_wh * 3600 / since_start if since_start > 0 else None
    if power is None:
        risk = Risk.UNAVOIDABLE if evidence.low_wh > budget else Risk.STALE
        return CapacityAssessment(*common, risk, evidence, elapsed_average)

    # Extrapolation beyond the energy sample is provisional. Use the higher rate until an
    # intervention can plausibly be confirmed; then project the sustained estimate.
    recent_w = max(0.0, power.value, sustained_w or 0)
    estimate_upper_wh = evidence.high_wh + max(recent_w, observed_gap_w) * age / 3600
    available = budget - estimate_upper_wh
    allowed_w = max(0.0, available) * 3600 / remaining
    guard_s = min(_LATENCY_S, remaining)
    tail_s = remaining - guard_s
    guard_wh = recent_w * guard_s / 3600
    projection_wh = estimate_upper_wh + guard_wh + (sustained_w or 0) * tail_s / 3600

    if evidence.low_wh > budget:
        risk = Risk.UNAVOIDABLE
    elif projection_wh > budget:
        risk = Risk.AT_RISK
    elif sustained_w is None:
        return CapacityAssessment(
            *common,
            Risk.WAITING,
            evidence,
            elapsed_average,
            remaining_budget_wh=available,
            remaining_allowed_average_w=allowed_w,
        )
    else:
        risk = Risk.WITHIN_TARGET

    return CapacityAssessment(
        *common,
        risk,
        evidence,
        elapsed_average,
        projection_wh / _QUARTER_HOURS,
        available,
        allowed_w,
        max(0.0, projection_wh - budget) * 3600 / (tail_s or remaining),
    )
