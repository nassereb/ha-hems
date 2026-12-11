"""Coalesce simulation evidence into one bounded Recorder snapshot per five minutes."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .models.battery import GridLease, Proposal
from .diagnostics import COMMISSIONING, decision_reason, resume_blockers

if TYPE_CHECKING:
    from .models.state import HemsState

WINDOW = timedelta(minutes=5)
_MAX_EXAMPLES = 8


@dataclass(frozen=True, slots=True)
class Sample:
    start: datetime
    fields: dict[str, Any]


def _window(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    return now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)


def _proposal(proposal: Proposal, slots: dict[str, int]) -> dict[str, Any]:
    value = proposal.value
    if isinstance(value, GridLease):
        value = {
            "watts": value.watts,
            "method": value.method,
            "expires": value.expires_at.isoformat(),
        }
    return {"slot": slots.get(proposal.battery), "setting": proposal.setting, "value": value}


class SimulationMonitor:
    """Keep transient proposals between samples without emitting an HA event per proposal."""

    def __init__(self) -> None:
        self.latest: Sample | None = None
        self._start: datetime | None = None
        self._state: HemsState | None = None
        self._last_proposal: tuple | None = None
        self._peak_w: float | None = None
        self._forecast_w: float | None = None
        self._blockers: set[str] = set()
        self._risks: set[str] = set()
        self._notices: set[str] = set()
        self._counts: Counter[str] = Counter()
        self._examples: list[dict[str, Any]] = []
        self._counter_run = uuid4().hex
        self._counter_epoch = 0
        self._counter_at: datetime | None = None
        self._counter_wh: float | None = None

    def observe(self, state: HemsState) -> None:
        start = _window(state.evaluated_at)
        if self._state and state.evaluated_at < self._state.evaluated_at:
            return  # Do not publish duplicate intervals after a backward clock adjustment.
        if start != self._start:
            if self._start is not None and self._state is not None:
                self.latest = Sample(self._start, self._snapshot(self._state))
            self._start = start
            self._peak_w = self._forecast_w = None
            self._blockers.clear()
            self._risks.clear()
            self._notices.clear()
            self._counts.clear()
            self._examples.clear()
        self._state = state
        reading = state.meter.imported_energy
        if reading and (self._counter_at is None or reading.reported_at > self._counter_at):
            if self._counter_wh is not None and reading.value < self._counter_wh:
                self._counter_epoch += 1
            self._counter_at, self._counter_wh = reading.reported_at, reading.value
        if state.meter.power is not None:
            self._peak_w = max(self._peak_w or 0, state.meter.power.value)
        if (forecast := state.capacity.predicted_final_w) is not None:
            self._forecast_w = max(self._forecast_w or 0, forecast)
        self._blockers.update(state.simulation.batteries.blocked)
        self._blockers.update(resume_blockers(state))
        self._risks.add(state.capacity.risk)
        self._notices.update(state.simulation.coordination.notices)
        item = state.simulation.coordination.next_step
        native = state.simulation.batteries.proposals
        if item is not None:
            # Coordination owns the only pending intervention, including while it waits.
            signature = ("intervention", item.ticket)
            code = item.public_code
            native = item.native
        elif native:
            signature = ("native", native)
            code = "native_battery_settings"
        else:
            self._last_proposal = None
            return
        if signature != self._last_proposal:
            self._counts[code] += 1
            if len(self._examples) < _MAX_EXAMPLES:
                slots = {battery.key: slot for slot, battery in enumerate(state.fleet, 1)}
                self._examples.append(
                    {
                        "time": state.evaluated_at.isoformat(),
                        "step": code,
                        "load": item.load if item else None,
                        "native": [_proposal(proposal, slots) for proposal in native],
                        "capacity_risk": state.capacity.risk,
                        "reason": decision_reason(state.simulation.batteries.strategy),
                    }
                )
        self._last_proposal = signature

    def _snapshot(self, state: HemsState) -> dict[str, Any]:
        meter, capacity, battery, loads = (
            state.meter,
            state.capacity,
            state.simulation.batteries,
            state.simulation.coordination,
        )
        evidence = capacity.evidence
        return {
            "schema": 1,
            "simulation_only": True,
            "native_control_armed": state.live.armed,
            "observed_at": state.evaluated_at.isoformat(),
            "measurements": {
                "grid_w": meter.power.value if meter.power else None,
                "grid_peak_import_w": self._peak_w,
                "import_counter_wh": meter.imported_energy.value if meter.imported_energy else None,
                "import_counter_segment": f"{self._counter_run}:{self._counter_epoch}",
                "import_counter_at": meter.imported_energy.reported_at.isoformat()
                if meter.imported_energy
                else None,
                "meter_demand_so_far_w": meter.native_demand.value if meter.native_demand else None,
                "monthly_peak_w": capacity.monthly_peak_w,
                "solar_w": state.measured_pv.value if state.measured_pv else None,
                "load_w": {a.load.value: a.watts(state.evaluated_at) for a in state.appliances},
                "batteries": [
                    {
                        "soc_pct": b.soc,
                        "mode": b.mode,
                        "ac_w": b.ac.value if b.ac else None,
                        "charge_limit_w": b.max_charge_w,
                        "discharge_limit_w": b.max_discharge_w,
                        "charge_cutoff_pct": b.charge_cutoff,
                        "discharge_cutoff_pct": b.discharge_cutoff,
                    }
                    for b in state.fleet
                ],
            },
            "capacity_estimates": {
                "quarter_start": capacity.quarter.start.isoformat(),
                "target_w": capacity.target_w,
                "elapsed_average_w": capacity.elapsed_average_w,
                "evidence_at": evidence.as_of.isoformat() if evidence else None,
                "evidence_wh": [evidence.low_wh, evidence.high_wh] if evidence else None,
                "source": evidence.source if evidence else None,
                "predicted_final_average_w": capacity.predicted_final_w,
                "max_predicted_final_average_w": self._forecast_w,
                "risk": capacity.risk,
                "observed_risks": sorted(self._risks),
            },
            "hypothetical": {
                "strategy": battery.strategy,
                "reason": decision_reason(battery.strategy),
                "coordination_status": loads.status,
                "proposal_counts": dict(self._counts),
                "proposal_examples": self._examples.copy(),
                "blockers": sorted(self._blockers),
                "unverified_commissioning": sorted(COMMISSIONING),
                "notification_proposals": sorted(self._notices),
            },
        }
