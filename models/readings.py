"""Timestamped measurements shared by telemetry, forecasting and control.

Preserves source report times for freshness checks and provides unit conversion
that rejects invalid values instead of turning missing data into zero.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite


@dataclass(frozen=True, slots=True)
class Reading[T]:
    """A source value and its report time, used to check age and clock alignment.

    A repeated value can still be fresh; report time is distinct from change time.
    """

    value: T
    reported_at: datetime

    def is_fresh(self, now: datetime, max_age: timedelta) -> bool:
        if self.reported_at.utcoffset() is None or now.utcoffset() is None:
            return False
        return timedelta(0) <= now.astimezone(UTC) - self.reported_at.astimezone(UTC) <= max_age


@dataclass(frozen=True, slots=True)
class MeterSnapshot:
    """The grid meter inputs used for quarter-hour forecasting and display.

    Power is signed W; cumulative imported energy is import-only Wh. Native
    demand, monthly peak and tariff readings are optional.
    """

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
