"""Serialized, observation-driven appliance proposals; no device executor."""

from datetime import datetime, timedelta
from math import isfinite

from ..models.appliances import (
    ACTIVE_W,
    CONTROL_MAX_AGE,
    IDLE_W,
    Appliance,
    CommandReceipt,
    Coordination,
    Intervention,
    Load,
    LoadSnapshot,
    Operation,
    PauseOwner,
    Recovery,
    Step,
)
from ..models.battery import Proposal, Setting, WorkMode
from .capacity import Risk
from ..const import METER_MAX_AGE

CAPACITY_RISK = {Risk.AT_RISK, Risk.UNAVOIDABLE}
_HEATER_RESTART_W = 2500
_MIN_EFFECT_W = 30


class ApplianceSupervisor:
    """Keep proposals, submission evidence and observed effects separate."""

    def __init__(self, recovery: Recovery = Recovery(), stored: dict | None = None) -> None:
        self.recovery = recovery
        self._owners: dict[Load, PauseOwner] = {}
        self._resume_blocked: set[Load] = set()
        self._repause_until: dict[Load, datetime] = {}
        self._notified: dict[str, str] = {}
        self._rank = Step.STOP_GRID
        self._pending: Intervention | None = None
        self._receipt: CommandReceipt | None = None
        self._last_outcome: str | None = None
        self._good_since: datetime | None = None
        self._recovery_since: datetime | None = None
        self._resume_after: datetime | None = None
        self._last_now: datetime | None = None
        self._serial = 0
        self._stop_signature: tuple = ()
        self._native_seen: set[tuple[Proposal, ...]] = set()
        self._notices: list[str] = []
        self._restore(stored)
        self._unrevalidated = set(self._owners)
        self._boot_at: datetime | None = None

    def _restore(self, data: dict | None) -> None:
        if not isinstance(data, dict):
            return
        for load in (Load.EV, Load.WASHER):
            try:
                until = datetime.fromisoformat(data["repause_until"][load.value])
                if until.utcoffset() is not None:
                    self._repause_until[load] = until
            except KeyError, TypeError, ValueError:
                pass
            try:
                row = data["owners"][load.value]
                self._owners[load] = PauseOwner.from_json(load, row)
                if row.get("resume_blocked") is True:
                    self._resume_blocked.add(load)
            except KeyError, TypeError, ValueError, OverflowError:
                continue
        notices = data.get("notices", {})
        if isinstance(notices, dict):
            self._notified = {
                key: value
                for key, value in list(notices.items())[-32:]
                if isinstance(key, str)
                and len(key) <= 80
                and isinstance(value, str)
                and len(value) <= 60
            }

    def storage_data(self) -> dict:
        """Only verified ownership and bounded notification keys survive a restart."""
        return {
            "owners": {
                load.value: {
                    "session": owner.session,
                    "marker": owner.marker,
                    "since": owner.since.isoformat(),
                    "restart_w": owner.restart_w,
                    "previous_mode": owner.previous_mode,
                    "resume_blocked": load in self._resume_blocked,
                }
                for load, owner in self._owners.items()
            },
            "repause_until": {
                load.value: until.isoformat() for load, until in self._repause_until.items()
            },
            "notices": dict(self._notified),
        }

    @property
    def ev_pause_owned(self) -> bool:
        """Even unrevalidated ownership inhibits optional charging, never authorizes resume."""
        return Load.EV in self._owners

    def _notify(self, code: str, bucket: datetime) -> bool:
        key = bucket.isoformat()
        if self._notified.get(code) == key:
            return False
        self._notified.pop(code, None)
        self._notified[code] = key
        if len(self._notified) > 32:
            self._notified.pop(next(iter(self._notified)))
        self._notices.append(code)
        return True

    def _owner_matches(self, device: Appliance, owner: PauseOwner, now: datetime) -> bool:
        watts = device.watts(now)
        return (
            owner.since <= now
            and device.session == owner.session
            and device.pause_marker == owner.marker
            and device.state(now) is Operation.PAUSED
            and watts is not None
            and watts <= IDLE_W
            and (device.load is not Load.EV or device.mode_at(now) == "paused")
        )

    def _check_owners(self, s: LoadSnapshot) -> None:
        for load, owner in tuple(self._owners.items()):
            device = s.load(load)
            op = device.state(s.now)
            mode = device.mode_at(s.now)
            expected_resume = (
                self._pending is not None
                and self._pending.step is Step.RESUME
                and self._pending.load is load
            )
            contradicts = (
                (device.session is not None and device.session != owner.session)
                or (device.pause_marker is not None and device.pause_marker != owner.marker)
                or (op is not None and op is not Operation.PAUSED)
                or (load is Load.EV and mode is not None and mode != "paused")
            )
            if contradicts and not expected_resume:
                self._owners.pop(load)
                self._resume_blocked.discard(load)
                self._unrevalidated.discard(load)
                self._hold_repause(load, s.now)
                if op not in {Operation.IDLE, Operation.FINISHED}:
                    self._notify(f"{load}_manual_override", owner.since)
                self._resume_after = s.now + timedelta(seconds=self.recovery.hold_seconds)
                continue
            if (
                load in self._unrevalidated
                and self._owner_matches(device, owner, s.now)
                and device.operation.reported_at > self._boot_at
                and device.power.reported_at > self._boot_at
                and (load is not Load.EV or device.mode.reported_at > self._boot_at)
            ):
                self._unrevalidated.discard(load)
            if s.now - owner.since >= timedelta(seconds=self.recovery.warn_after_seconds):
                self._notify(f"{load}_pause_duration_warning", owner.since)
            if (
                load is Load.EV
                and device.deadline is not None
                and device.deadline.utcoffset() is not None
                and device.deadline - s.now <= timedelta(minutes=30)
            ):
                self._notify("ev_deadline_approaching", device.deadline)

    def _hold_repause(self, load: Load, now: datetime) -> None:
        self._repause_until[load] = now + timedelta(seconds=self.recovery.minimum_pause_seconds)

    @staticmethod
    def _meter_after(s: LoadSnapshot, after: datetime) -> bool:
        return (
            s.grid is not None
            and s.grid.reported_at > after
            and s.grid.is_fresh(s.now, METER_MAX_AGE)
            and s.capacity.evidence is not None
            and s.capacity.evidence.as_of > after
            and s.capacity.evidence.as_of <= s.now
            and s.capacity.risk not in {Risk.STALE, Risk.METER_CONFLICT}
        )

    def _fresh_meter(self, s: LoadSnapshot) -> bool:
        return self._meter_after(s, s.now - METER_MAX_AGE)

    @staticmethod
    def _native_observed(s: LoadSnapshot, p: Intervention, after: datetime) -> bool:
        fleet = {battery.key: battery for battery in s.batteries}
        for command in p.native:
            b = fleet.get(command.battery)
            if (
                b is None
                or b.ac is None
                or b.ac.reported_at <= after
                or not b.ac.is_fresh(s.now, CONTROL_MAX_AGE)
            ):
                return False
            if command.setting is Setting.STOP_GRID:
                if b.grid_lease is not None or b.ac.value < -IDLE_W:
                    return False
            else:
                observed = {
                    Setting.MODE: b.mode,
                    Setting.DISCHARGE_W: b.max_discharge_w,
                    Setting.CHARGE_W: b.max_charge_w,
                    Setting.DISCHARGE_SOC: b.discharge_cutoff,
                    Setting.CHARGE_SOC: b.charge_cutoff,
                }.get(command.setting)
                if observed != command.value:
                    return False
        if p.discharge_before:
            return all(
                max(0, fleet[key].ac.value) - initial >= _MIN_EFFECT_W
                for key, initial in p.discharge_before
            )
        return bool(p.native)

    def _appliance_observed(self, s: LoadSnapshot, p: Intervention, after: datetime) -> bool:
        device = s.load(p.load)
        state = device.state(s.now)
        watts = device.watts(s.now)
        if (
            state is None
            or watts is None
            or device.operation.reported_at <= after
            or device.power.reported_at <= after
        ):
            return False
        if p.step is Step.RESUME:
            if device.session != p.session or not (
                state is Operation.ACTIVE
                and watts >= ACTIVE_W
                or (device.load is Load.EV and state is Operation.WAITING)
            ):
                return False
            return device.load is not Load.EV or (
                device.mode_at(s.now) == p.previous_mode and device.mode.reported_at > after
            )
        return (
            state is Operation.PAUSED
            and watts <= IDLE_W
            and (
                device.load is not Load.EV
                or (device.mode_at(s.now) == "paused" and device.mode.reported_at > after)
            )
        )

    def _finish_pending(self, s: LoadSnapshot, receipt: CommandReceipt | None) -> None:
        p = self._pending
        if p is None:
            return
        if (
            self._receipt is None
            and receipt is not None
            and receipt.ticket == p.ticket
            and receipt.submitted_at.utcoffset() is not None
            and p.proposed_at <= receipt.submitted_at <= min(p.expires_at, s.now)
        ):
            self._receipt = receipt
        ack = self._receipt
        after = ack.submitted_at if ack else p.proposed_at
        already_stopped = False
        if p.step in {Step.PAUSE_EV, Step.PAUSE_WASHER}:
            device = s.load(p.load)
            watts = device.watts(s.now)
            already_stopped = (
                device.state(s.now) in {Operation.FINISHED, Operation.IDLE}
                and watts is not None
                and watts <= IDLE_W
                and device.operation.reported_at > after
                and device.power.reported_at > after
            )
        observed = (
            self._native_observed(s, p, after)
            if p.native
            else self._appliance_observed(s, p, after)
            if p.load is not None and p.notice is None
            else p.notice is not None
        )
        if (observed or already_stopped) and self._meter_after(s, after):
            self._last_outcome = (
                "session_completed_or_stopped_externally"
                if already_stopped
                else "reassessed_after_notice_proposal"
                if p.notice
                else "readback_observed_after_submission"
                if ack and ack.accepted
                else "change_observed_without_hems_confirmation"
            )
            if (
                not already_stopped
                and p.step in {Step.PAUSE_EV, Step.PAUSE_WASHER}
                and ack
                and ack.accepted
            ):
                device = s.load(p.load)
                if (
                    p.session
                    and device.session == p.session
                    and ack.pause_marker
                    and device.pause_marker == ack.pause_marker
                    and p.restart_w is not None
                ):
                    self._owners[p.load] = PauseOwner(
                        p.load,
                        p.session,
                        ack.pause_marker,
                        device.operation.reported_at,
                        p.restart_w,
                        p.previous_mode,
                    )
                    self._resume_blocked.discard(p.load)
            elif p.step is Step.RESUME:
                self._owners.pop(p.load, None)
                self._resume_blocked.discard(p.load)
                self._unrevalidated.discard(p.load)
                self._hold_repause(p.load, s.now)
                self._resume_after = s.now + timedelta(seconds=self.recovery.hold_seconds)
        else:
            rejected = ack is not None and not ack.accepted
            barrier = after if rejected else p.expires_at
            if s.now < barrier or not self._meter_after(s, barrier):
                return
            self._last_outcome = (
                "submission_rejected"
                if rejected
                else "readback_timed_out"
                if ack
                else "proposal_expired_unexecuted"
            )
            if p.step is Step.RESUME:
                self._resume_blocked.add(p.load)
                self._resume_after = s.now + timedelta(seconds=self.recovery.hold_seconds)
            self._notify(f"{p.step.name.lower()}_{self._last_outcome}", s.capacity.quarter.start)
        if p.step is not Step.RESUME:
            # Confirmed preparation or delivery can be followed by a different native adjustment.
            if p.step is not Step.DISCHARGE or not observed:
                self._rank = Step(min(max(int(self._rank), p.step + 1), Step.RESUME))
        self._pending = self._receipt = None

    def _issue(
        self,
        s: LoadSnapshot,
        step: Step,
        *,
        device: Appliance | None = None,
        native: tuple[Proposal, ...] = (),
        notice: str | None = None,
        owner: PauseOwner | None = None,
    ) -> Intervention:
        self._serial += 1
        timeout = 75 if step in {Step.PAUSE_EV, Step.RESUME} else 35
        if notice:
            timeout = 10
        elif s.capacity.risk is Risk.UNAVOIDABLE or s.capacity.remaining_s < 45:
            timeout = min(timeout, max(5, s.capacity.remaining_s / 2), 15)
        restart = None
        mode = None
        if device is not None:
            mode = owner.previous_mode if owner else device.mode_at(s.now)
            estimate = device.restart_w
            if estimate is None or not isfinite(estimate) or estimate <= 0:
                estimate = _HEATER_RESTART_W if device.load is Load.WASHER else 0
            restart = max(estimate, device.watts(s.now) or 0) or None
        current = {b.key: b for b in s.batteries}
        starting = tuple(
            (c.battery, max(0, current[c.battery].ac.value))
            for c in native
            if c.setting is Setting.DISCHARGE_W
            and isinstance(c.value, int)
            and c.battery in current
            and current[c.battery].ac is not None
            and c.value > (current[c.battery].max_discharge_w or 0)
        )
        self._pending = Intervention(
            f"{s.now.isoformat()}:{self._serial}",
            step,
            s.now,
            s.now + timedelta(seconds=timeout),
            device.load if device else None,
            native,
            device.session if device else None,
            mode,
            restart,
            starting,
            notice,
        )
        return self._pending

    def _resume_candidate(self, s: LoadSnapshot) -> tuple[Appliance, PauseOwner] | None:
        if not self._owners or self._resume_after is not None and self._resume_after > s.now:
            return None
        for load in (Load.EV, Load.WASHER):  # An owned or uncertain EV pause retains priority.
            owner = self._owners.get(load)
            if owner is None:
                continue
            if load is Load.WASHER and s.load(Load.EV).state(s.now) is Operation.WAITING:
                return None
            device = s.load(load)
            if (
                load in self._unrevalidated
                or load in self._resume_blocked
                or not device.can_resume
                or not self._owner_matches(device, owner, s.now)
            ):
                return None
            if (s.now - owner.since).total_seconds() < self.recovery.minimum_pause_seconds:
                return None
            c = s.capacity
            net = s.battery_plan.net_demand_w
            if (
                c.predicted_final_w is None
                or c.remaining_allowed_average_w is None
                or net is None
                or c.predicted_final_w + owner.restart_w * c.remaining_s / 900
                > c.target_w - self.recovery.margin_w
                or max(0, net, s.grid.value) + owner.restart_w + self.recovery.margin_w
                > min(c.target_w, c.remaining_allowed_average_w)
            ):
                return None
            return device, owner
        return None

    def observe(self, s: LoadSnapshot, receipt: CommandReceipt | None = None) -> Coordination:
        """Propose at most one load intervention and require fresh post-proposal observations."""
        self._notices = []
        if self._last_now is not None and s.now < self._last_now:
            self.__init__(self.recovery, self.storage_data())
        if self._last_now is not None and s.now - self._last_now > METER_MAX_AGE:
            self._good_since = self._recovery_since = None
        self._last_now = s.now
        self._boot_at = self._boot_at or s.now
        self._repause_until = {
            load: until for load, until in self._repause_until.items() if until > s.now
        }
        self._check_owners(s)
        self._finish_pending(s, receipt)
        ev = s.load(Load.EV)
        priority = (
            ev.active(s.now)
            or ev.state(s.now) in {Operation.PAUSED, Operation.WAITING}
            or self.ev_pause_owned
        )
        urgent = s.capacity.risk in CAPACITY_RISK
        fresh = self._fresh_meter(s)
        if (
            self._pending is not None
            and self._pending.step is Step.RESUME
            and self._receipt is None
            and (urgent or not fresh or s.capacity.risk is not Risk.WITHIN_TARGET)
        ):
            self._pending = None
            self._last_outcome = "resume_proposal_withdrawn"
            self._recovery_since = None
        if (
            self._pending is not None
            and self._pending.step is not Step.RESUME
            and self._receipt is None
            and fresh
            and s.capacity.risk is Risk.WITHIN_TARGET
            and (self._pending.step is not Step.STOP_GRID or not priority)
        ):
            if self._pending.step is Step.STOP_GRID:
                self._stop_signature = ()
            self._pending = None
            self._last_outcome = "intervention_withdrawn_after_reassessment"
        if (
            self._pending is not None
            and self._pending.step is not Step.STOP_GRID
            and self._receipt is None
            and not fresh
        ):
            self._pending = None
            self._last_outcome = "intervention_withdrawn_unreliable_meter"
        charge_stop = tuple(c for c in s.battery_plan.proposals if c.setting is Setting.STOP_GRID)
        stop_targets = {c.battery for c in charge_stop}
        stop_signature = tuple((b.key, b.grid_lease) for b in s.batteries if b.key in stop_targets)
        stable = fresh and s.capacity.risk is Risk.WITHIN_TARGET
        if stable:
            self._good_since = self._good_since or s.now
            if s.grid.reported_at >= self._good_since + timedelta(
                seconds=self.recovery.hold_seconds
            ) and (
                s.capacity.evidence.as_of
                >= self._good_since + timedelta(seconds=self.recovery.hold_seconds)
            ):
                self._rank = Step.STOP_GRID
                self._native_seen.clear()
        else:
            self._good_since = self._recovery_since = None

        pending = self._pending
        if (
            charge_stop
            and (priority or urgent)
            and stop_signature != self._stop_signature
            and (pending is None or pending.step is not Step.STOP_GRID and self._receipt is None)
        ):
            # A safety stop may pre-empt an unsubmitted proposal, not a dispatched transaction.
            self._issue(s, Step.STOP_GRID, native=charge_stop)
            self._stop_signature = stop_signature
            return self._view("proposal_only", priority, True)
        if pending is not None:
            return self._view("waiting_reassessment", priority, True)
        if not fresh:
            return self._view("meter_unreliable", priority, True)
        if urgent:
            return self._intervene(s, priority)
        candidate = self._resume_candidate(s) if stable else None
        if candidate is not None:
            self._recovery_since = self._recovery_since or s.now
            if s.grid.reported_at >= self._recovery_since + timedelta(
                seconds=self.recovery.hold_seconds
            ) and s.capacity.evidence.as_of >= self._recovery_since + timedelta(
                seconds=self.recovery.hold_seconds
            ):
                self._issue(s, Step.RESUME, device=candidate[0], owner=candidate[1])
                self._recovery_since = None
                return self._view("proposal_only", priority, True)
        else:
            self._recovery_since = None
        return self._view(
            "hold_owned_pause" if self._owners else "monitoring",
            priority,
            priority
            or bool(self._owners)
            or ev.state(s.now) not in {Operation.FINISHED, Operation.IDLE}
            or ev.watts(s.now) is None,
        )

    def _intervene(self, s: LoadSnapshot, priority: bool) -> Coordination:
        for step in (
            Step.STOP_GRID,
            Step.PAUSE_EV,
            Step.DISCHARGE,
            Step.PAUSE_WASHER,
            Step.DISHWASHER_NOTICE,
            Step.DRYER_NOTICE,
        ):
            if step < self._rank:
                continue
            self._rank = step
            if step is Step.STOP_GRID:
                if any(
                    b.grid_lease is not None
                    or (
                        b.mode in {WorkMode.MANUAL, WorkMode.TRADE}
                        and b.ac is not None
                        and b.ac.value < -IDLE_W
                    )
                    for b in s.batteries
                ):
                    self._notify("battery_grid_stop_unverified", s.capacity.quarter.start)
            elif step is Step.DISCHARGE:
                native = tuple(
                    c
                    for c in s.battery_plan.proposals
                    if c.setting not in {Setting.START_GRID, Setting.STOP_GRID}
                )
                ev = s.load(Load.EV)
                if (
                    native
                    and native not in self._native_seen
                    and any(t.discharge_w for t in s.battery_plan.targets)
                    and (not ev.active(s.now) or s.capacity.risk is Risk.UNAVOIDABLE)
                    and not any(b.grid_lease is not None for b in s.batteries)
                ):
                    self._native_seen.add(native)
                    self._issue(s, step, native=native)
                    return self._view("proposal_only", priority, True)
            else:
                load = {
                    Step.PAUSE_EV: Load.EV,
                    Step.PAUSE_WASHER: Load.WASHER,
                    Step.DISHWASHER_NOTICE: Load.DISHWASHER,
                    Step.DRYER_NOTICE: Load.DRYER,
                }[step]
                device = s.load(load)
                if not device.active(s.now):
                    continue
                if (
                    step in {Step.PAUSE_EV, Step.PAUSE_WASHER}
                    and device.can_pause
                    and device.state(s.now) is Operation.ACTIVE
                    and (device.watts(s.now) or 0) >= ACTIVE_W
                    and (
                        load is not Load.EV
                        or device.mode_at(s.now) in {"smart_charge", "max_charge"}
                    )
                    and (load not in self._repause_until or s.capacity.risk is Risk.UNAVOIDABLE)
                ):
                    if (
                        load is Load.EV
                        and device.deadline is not None
                        and device.deadline.utcoffset() is not None
                        and device.deadline - s.now <= timedelta(minutes=30)
                    ):
                        self._notify("ev_deadline_approaching", device.deadline)
                    self._issue(s, step, device=device)
                    return self._view("proposal_only", priority, True)
                code = f"{load}_consumption_notice"
                if self._notify(code, s.capacity.quarter.start):
                    self._issue(s, step, device=device, notice=code)
                    return self._view("proposal_only", priority, True)
        self._rank = Step.RESUME
        return self._view("capacity_options_exhausted", priority, True)

    def _view(self, status: str, priority: bool, grid_inhibited: bool) -> Coordination:
        return Coordination(
            status,
            self._pending,
            tuple(self._notices),
            tuple(sorted(self._owners)),
            priority or self.ev_pause_owned,
            grid_inhibited or self.ev_pause_owned,
            self._last_outcome,
            next(reversed(self._notified), None),
        )
