"""Choose battery power targets for the current household situation.

Uses the shared battery calculations with live allocation preferences, including
charge level and existing native discharge caps. Returns targets for safety checks.
"""

from ..control.permissions import SITE_SOLAR_LIMIT_W, SOLAR_LIMIT_W
from ..models.battery import Battery, FleetSnapshot, Target
from .battery import _BatteryPlanner


class LiveBatteryPlanner(_BatteryPlanner):
    """Prefer fuller batteries for discharge while keeping allocations stable.

    Existing native discharge caps influence selection; the control pipeline
    decides which resulting target can become a command.
    """

    unit_charge_limit_w = SOLAR_LIMIT_W
    fleet_charge_limit_w = SITE_SOLAR_LIMIT_W

    def _allocation_order(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *, discharge: bool,
    ) -> tuple[set[str], list[tuple[Battery, Target]]]:
        # Discharge preferences follow observed native caps.
        previous = (
            {b.key for b in s.batteries if b.max_discharge_w}
            if discharge else {t.key for t in self._prior if t.charge_w}
        )
        ordered = sorted(
            zip(s.batteries, targets, strict=True),
            key=lambda pair: (
                (-pair[0].soc if discharge else pair[0].soc)
                - (3 if pair[0].key in previous else 0),
                discharge and pair[0].key not in previous,
                pair[0].key,
            ),
        )
        return previous, ordered

    def _allocation_result(
        self, targets: tuple[Target, ...], ordered: list[tuple[Battery, Target]],
        result: dict[str, Target], *, discharge: bool,
    ) -> tuple[Target, ...]:
        if discharge:
            return tuple(result[b.key] for b, _ in ordered)
        return tuple(result[t.key] for t in targets)
