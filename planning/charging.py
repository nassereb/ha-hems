"""Authorize charging based on the off-peak window and current import budget."""

from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from ..const import BATTERY_MAX_AGE, METER_MAX_AGE
from ..models.charging import ChargeActivity, ChargePermission
from ..models.readings import Reading
from ..settings import off_peak
from .capacity import CapacityAssessment, Risk, quarter_at

_MARGIN_W = 100
_STOP_BUFFER = timedelta(seconds=30)
_ROLLOVER_GRACE = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class ChargeInputs:
    now: datetime
    grid: Reading[float] | None
    capacity: CapacityAssessment
    activity: ChargeActivity

    def has_fresh_grid(self, now: datetime) -> bool:
        return (
            self.activity.available
            and timedelta(0) <= now - self.now <= METER_MAX_AGE
            and self.grid is not None
            and self.grid.is_fresh(now, METER_MAX_AGE)
        )

    def has_headroom(self, now: datetime, charging_w: float = 0) -> bool:
        capacity = self.capacity
        return (
            self.has_fresh_grid(now)
            and capacity.quarter == quarter_at(now)
            and capacity.risk is Risk.WITHIN_TARGET
            and capacity.evidence is not None
            and timedelta(0) <= now - capacity.evidence.as_of <= METER_MAX_AGE
            and capacity.remaining_allowed_average_w is not None
            and max(0, self.grid.value + max(0, self.activity.watts - charging_w)) + _MARGIN_W
            <= min(capacity.target_w, capacity.remaining_allowed_average_w)
        )


class ChargingPolicy:
    """Keep energy-evidence rollover state entirely on the household side."""

    def __init__(self, local_tz: tzinfo) -> None:
        self._local_tz = local_tz
        self._current: ChargeInputs | None = None
        self._rollover_from: ChargeInputs | None = None
        self.waiting_reason: str | None = None

    def _in_window(self, now: datetime) -> bool:
        return off_peak(now, self._local_tz) and off_peak(now + _STOP_BUFFER, self._local_tz)

    def observe(self, frame: ChargeInputs) -> ChargePermission:
        if self._current is not None and quarter_at(self._current.now) != quarter_at(frame.now):
            self._rollover_from = self._current if frame.activity.confirmed else None
        if frame.capacity.quarter == quarter_at(frame.now) and (
            frame.capacity.risk is not Risk.WAITING or frame.capacity.evidence is not None
        ):
            self._rollover_from = None
        self._current = frame
        previous = self._rollover_from
        in_window = self._in_window(frame.now)
        may_start = in_window and frame.has_headroom(frame.now)
        if may_start:
            self.waiting_reason = None
        elif in_window:
            self.waiting_reason = "Waiting for grid headroom"
        else:
            self.waiting_reason = "Waiting for off-peak hours"

        def can_continue(now: datetime, charging_w: float, confirmed: bool) -> bool:
            return self._in_window(now) and (
                frame.has_headroom(now, charging_w)
                or confirmed and _rollover_headroom(frame, previous, now)
            )

        def next_check(now: datetime) -> datetime:
            quarter = quarter_at(now)
            deadline = quarter.start + _ROLLOVER_GRACE
            if now >= deadline:
                deadline = quarter.end
            deadline = min(deadline, frame.now + METER_MAX_AGE)
            if frame.grid is not None:
                deadline = min(deadline, frame.grid.reported_at + METER_MAX_AGE)
            evidence = frame.capacity.evidence
            if evidence is None and previous is not None:
                evidence = previous.capacity.evidence
            return min(deadline, evidence.as_of + METER_MAX_AGE) if evidence is not None else deadline

        return ChargePermission(may_start, can_continue, next_check)


def _rollover_headroom(
    frame: ChargeInputs, previous: ChargeInputs | None, now: datetime,
) -> bool:
    """Bridge the first missing energy report for an already confirmed charge."""
    quarter = quarter_at(now)
    if not quarter.start <= now < quarter.start + _ROLLOVER_GRACE or not frame.has_fresh_grid(now):
        return False
    if quarter_at(frame.now).end == quarter.start:
        previous = frame
    elif not (
        frame.capacity.quarter == quarter
        and frame.capacity.risk is Risk.WAITING
        and frame.capacity.evidence is None
    ):
        return False
    power = previous.activity.power if previous is not None else None
    return (
        previous is not None
        and previous.capacity.quarter.end == quarter.start
        and timedelta(0) <= now - previous.now <= METER_MAX_AGE
        and previous.capacity.evidence is not None
        and timedelta(0) <= now - previous.capacity.evidence.as_of <= METER_MAX_AGE
        and previous.capacity.target_w == frame.capacity.target_w
        and power is not None and power.is_fresh(previous.now, BATTERY_MAX_AGE)
        and previous.has_headroom(previous.now, max(0, -power.value))
        and max(0, frame.grid.value) + _MARGIN_W < frame.capacity.target_w
    )
