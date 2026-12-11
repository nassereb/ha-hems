"""Hypothetical battery policy, including EV-first intervention and modeled proposals."""

from ..control.safety import stage
from ..models.battery import (
    FLEET_LIMIT_W, UNIT_LIMIT_W, Battery, EvState, FleetSnapshot, Proposal, Target,
)
from .battery import _BatteryPlanner


class SimulationBatteryPlanner(_BatteryPlanner):
    """Model actions using prior hypothetical allocations and simulation power ceilings."""

    unit_charge_limit_w = UNIT_LIMIT_W
    fleet_charge_limit_w = FLEET_LIMIT_W

    def _peak_correction(self, s: FleetSnapshot) -> float | None:
        return None

    def _wait_for_ev(self, s: FleetSnapshot, correction: float | None) -> bool:
        return s.ev is EvState.UNKNOWN or (
            s.ev is EvState.ACTIVE and not s.ev_intervention_exhausted
        )

    def _proposals(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *,
        ready: bool, emergency: bool, grid_eligible: bool,
    ) -> tuple[tuple[Proposal, ...], tuple[str, ...]]:
        return stage(
            s, self._site, targets, aligned=ready,
            can_increase=emergency or self._settle_until is None or s.now >= self._settle_until,
            grid_eligible=grid_eligible, unit_caps=self._policy.unit_caps,
        )

    def _allocation_order(
        self, s: FleetSnapshot, targets: tuple[Target, ...], *, discharge: bool,
    ) -> tuple[set[str], list[tuple[Battery, Target]]]:
        previous = {t.key for t in self._prior if (t.discharge_w if discharge else t.charge_w)}
        ordered = sorted(
            zip(s.batteries, targets, strict=True),
            key=lambda pair: (
                (-pair[0].soc if discharge else pair[0].soc)
                - (3 if pair[0].key in previous else 0),
                pair[0].key,
            ),
        )
        return previous, ordered

    def _allocation_result(
        self, targets: tuple[Target, ...], ordered: list[tuple[Battery, Target]],
        result: dict[str, Target], *, discharge: bool,
    ) -> tuple[Target, ...]:
        return tuple(result[t.key] for t in targets)
