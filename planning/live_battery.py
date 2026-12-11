"""Live battery targets with EV peak correction and observed allocation preferences."""

from ..control.permissions import SITE_SOLAR_LIMIT_W, SOLAR_LIMIT_W
from ..models.battery import Battery, EvState, FleetSnapshot, Proposal, Target
from .battery import _BatteryPlanner


class LiveBatteryPlanner(_BatteryPlanner):
    """Plan native targets; command selection remains in the live safety gate."""

    unit_charge_limit_w = SOLAR_LIMIT_W
    fleet_charge_limit_w = SITE_SOLAR_LIMIT_W

    def _peak_correction(self, s: FleetSnapshot) -> float | None:
        return s.ev_peak_correction_w

    def _wait_for_ev(self, s: FleetSnapshot, correction: float | None) -> bool:
        return s.ev is EvState.UNKNOWN or (
            s.ev is EvState.ACTIVE and correction is None and not s.ev_intervention_exhausted
        )

    def _proposals(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *,
        ready: bool, emergency: bool, grid_eligible: bool,
    ) -> tuple[tuple[Proposal, ...], tuple[str, ...]]:
        return (), ()  # LiveControlPipeline selects commands through safety.live_stage().

    def _allocation_order(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *, discharge: bool,
    ) -> tuple[set[str], list[tuple[Battery, Target]]]:
        # Discharge preferences follow observed native caps, not hypothetical history.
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
