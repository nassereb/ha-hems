"""Normalized, immutable HEMS telemetry with no Home Assistant dependencies."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite


@dataclass(frozen=True, slots=True)
class Reading[T]:
    """A source value and the time it was reported, not when it last changed."""

    value: T
    reported_at: datetime

    def is_fresh(self, now: datetime, max_age: timedelta) -> bool:
        if self.reported_at.utcoffset() is None or now.utcoffset() is None:
            return False
        return timedelta(0) <= now.astimezone(UTC) - self.reported_at.astimezone(UTC) <= max_age


@dataclass(frozen=True, slots=True)
class MeterSnapshot:
    """Signed grid W, monotonic import-only Wh, and optional meter diagnostics."""

    power: Reading[float] | None
    imported_energy: Reading[float] | None
    native_demand: Reading[float] | None
    monthly_peak: Reading[float] | None
    tariff_register: Reading[str] | None


def scaled_number(
    raw: str, unit: str | None, units: dict[str, float], *, allow_negative: bool
) -> float | None:
    """Normalize a finite source value, or reject it instead of treating it as zero."""
    if unit not in units:
        return None
    try:
        value = float(raw) * units[unit]
    except ValueError, OverflowError:
        return None
    if not isfinite(value) or (value < 0 and not allow_negative):
        return None
    return value
