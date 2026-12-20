"""Power authorization exchanged between household policy and battery control."""

from collections.abc import Callable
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
class ChargePermission:
    """Household approval to start or continue a charge at the reported power."""

    may_start: bool
    can_continue: Callable[[datetime, float, bool], bool]
    next_check: Callable[[datetime], datetime]
