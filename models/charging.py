"""Charging orders and battery feedback shared with household control."""

from dataclasses import dataclass
from datetime import datetime

from .readings import Reading


@dataclass(frozen=True, slots=True)
class ChargeActivity:
    watts: int
    power: Reading[float] | None
    confirmed: bool
    available: bool


@dataclass(frozen=True, slots=True)
class ChargeRequest:
    """Charge toward a fleet target, with explicit deadlines for starting and running."""

    target_soc: int
    power_w: int
    start_before: datetime | None
    run_before: datetime | None
    confirmed_window: tuple[datetime, datetime] | None = None

    def deadline(self, now: datetime, *, starting: bool, confirmed: bool = False) -> datetime | None:
        deadline = self.start_before if starting else self.run_before
        if deadline is not None and now < deadline:
            return deadline
        if not starting and confirmed and self.confirmed_window is not None:
            starts, expires = self.confirmed_window
            if starts <= now < expires:
                return expires
        return None
