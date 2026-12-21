"""Authorize charging based on the off-peak window and current import budget."""

from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from ..const import BATTERY_MAX_AGE, METER_MAX_AGE
from ..models.charging import ChargeActivity, ChargeRequest
from ..models.readings import Reading
from ..settings import off_peak
from .capacity import CapacityAssessment, Risk, quarter_at

_MARGIN_W = 100
_STOP_BUFFER = timedelta(seconds=30)
_ROLLOVER_GRACE = timedelta(seconds=5)
# Readings are still fresh at the exact maximum age.
_REPORT_LIFETIME = METER_MAX_AGE + timedelta(microseconds=1)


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

    def _off_peak_deadline(self, now: datetime, deadline: datetime) -> datetime | None:
        if not self._in_window(now):
            return None
        if self._in_window(deadline):
            return deadline
        # A report lasts seconds, so the only closing boundary it can cross
        # is the next weekday 07:00 local cutoff, less the stop buffer.
        close = deadline.astimezone(self._local_tz).replace(hour=7, minute=0, second=0, microsecond=0)
        return min(deadline, close.astimezone(now.tzinfo) - _STOP_BUFFER)

    def observe(self, frame: ChargeInputs, *, target_soc: int) -> ChargeRequest | None:
        if self._current is not None and quarter_at(self._current.now) != quarter_at(frame.now):
            self._rollover_from = self._current if frame.activity.confirmed else None
        if frame.capacity.quarter == quarter_at(frame.now) and (
            frame.capacity.risk is not Risk.WAITING or frame.capacity.evidence is not None
        ):
            self._rollover_from = None
        self._current = frame
        in_window = self._in_window(frame.now)
        may_start = in_window and frame.has_headroom(frame.now)
        if may_start:
            self.waiting_reason = None
        elif in_window:
            self.waiting_reason = "Waiting for grid headroom"
        else:
            self.waiting_reason = "Waiting for off-peak hours"

        power = frame.activity.power
        charging_w = max(0, -power.value) if power is not None else 0
        run_before = None
        if in_window and frame.has_headroom(frame.now, charging_w):
            run_before = self._off_peak_deadline(frame.now, min(
                frame.capacity.quarter.end,
                frame.now + _REPORT_LIFETIME,
                frame.grid.reported_at + _REPORT_LIFETIME,
                frame.capacity.evidence.as_of + _REPORT_LIFETIME,
            ))
        window = self._confirmed_window(frame)
        if run_before is None and window is None:
            return None
        return ChargeRequest(
            target_soc, frame.activity.watts, run_before if may_start else None, run_before, window,
        )

    def _confirmed_window(self, frame: ChargeInputs) -> tuple[datetime, datetime] | None:
        """Bound continuation across a missing report for an already confirmed charge."""
        quarter = quarter_at(frame.now)
        boundary, previous = quarter.end, frame
        if frame.capacity.quarter == quarter and (
            frame.capacity.risk is Risk.WAITING and frame.capacity.evidence is None
        ):
            boundary, previous = quarter.start, self._rollover_from
        if previous is None or not frame.has_fresh_grid(max(frame.now, boundary)):
            return None
        power, evidence = previous.activity.power, previous.capacity.evidence
        if (
            previous.capacity.quarter.end != boundary
            or previous.capacity.target_w != frame.capacity.target_w
            or evidence is None
            or power is None or not power.is_fresh(previous.now, BATTERY_MAX_AGE)
            or not previous.has_headroom(previous.now, max(0, -power.value))
            or max(0, frame.grid.value) + _MARGIN_W >= frame.capacity.target_w
        ):
            return None
        expires = self._off_peak_deadline(boundary, min(
            boundary + _ROLLOVER_GRACE,
            previous.now + _REPORT_LIFETIME,
            evidence.as_of + _REPORT_LIFETIME,
            frame.now + _REPORT_LIFETIME,
            frame.grid.reported_at + _REPORT_LIFETIME,
        ))
        if expires is None or expires <= max(frame.now, boundary):
            return None
        return boundary, expires
