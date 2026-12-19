"""Send authorized Marstek settings through Home Assistant and verify readbacks.

The adapter restricts service targets and values. The native executor serializes
commands and journals uncertainty so an interrupted write requires reconciliation.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W,
    IDLE_W,
    UNIT_LIMIT_W,
    Battery,
    FleetSnapshot,
    Proposal,
    Setting,
    WorkMode,
)
from ..telemetry.marstek import (
    TOP_UP_MAX_AGE,
    MarstekTelemetry,
    NativeSettingChange,
    TopUpControls,
    fresh_state,
    top_up_soc_range,
)
from .permissions import SOLAR_LIMIT_W, Control, Permission
from ..const import DEFAULT_TOP_UP_POWER_W, TOP_UP_POWER
from ..settings import NUMBERS

_LOGGER = logging.getLogger(__name__)
_WRITE_TIMEOUT = 15
_READ_TIMEOUT = 35
_DRIVER_ECHO = timedelta(seconds=4)
_DWELL = timedelta(seconds=30)
_AC_TOLERANCE_W = 5
_ATTR = {
    Setting.CHARGE_W: "max_charge_w",
    Setting.DISCHARGE_W: "max_discharge_w",
    Setting.CHARGE_SOC: "charge_cutoff",
    Setting.DISCHARGE_SOC: "discharge_cutoff",
    Setting.MODE: "mode",
}
_SCOPE = {
    Control.DISCHARGE: {Setting.DISCHARGE_W},
    Control.CAPACITY: {Setting.DISCHARGE_W},
    Control.RESERVE: {Setting.DISCHARGE_W, Setting.DISCHARGE_SOC},
    Control.CHARGE: {Setting.CHARGE_W, Setting.CHARGE_SOC},
    Control.MODE: {Setting.MODE},
}
_HARD_LIMIT = {
    Setting.DISCHARGE_W: UNIT_LIMIT_W,
    Setting.CHARGE_W: SOLAR_LIMIT_W,
    Setting.DISCHARGE_SOC: 100,
    Setting.CHARGE_SOC: 100,
}
type Candidate = tuple[Proposal, Control]


async def async_require_admin(hass: HomeAssistant, context: Context | None) -> None:
    if (
        context is None
        or context.user_id is None
        or context.parent_id is not None
        or (user := await hass.auth.async_get_user(context.user_id)) is None
        or not user.is_admin
    ):
        raise HomeAssistantError(
            "Native control requires a direct Home Assistant administrator action"
        )


def _signature(b: Battery) -> tuple:
    return tuple(getattr(b, attr) for attr in _ATTR.values())


class MarstekServiceAdapter:
    """Translate validated battery changes into existing HA entity services.

    Rechecks entity bindings and allowed values for ordinary control, native SOC
    charging and the Self Consumption handoff; does not write raw registers.
    """

    def __init__(self, hass: HomeAssistant, telemetry: MarstekTelemetry) -> None:
        self._hass = hass
        self._telemetry = telemetry

    def target(self, p: Proposal) -> str | None:
        if p.setting not in _ATTR:
            return None
        entity = self._telemetry.control_entity(p.battery, p.setting)
        domain, service = (
            ("select", "select_option") if p.setting is Setting.MODE else ("number", "set_value")
        )
        return (
            entity
            if entity
            and entity.startswith(f"{domain}.")
            and self._hass.services.has_service(domain, service)
            else None
        )

    def read(self, p: Proposal, now: datetime):
        return self._telemetry.control_readback(p.battery, p.setting, now)

    async def write(self, p: Proposal, expected_entity: str, context: Context) -> None:
        entity = self.target(p)
        if entity is None or entity != expected_entity:
            raise HomeAssistantError("Verified Marstek entity binding changed")
        if p.setting is Setting.MODE and p.value is WorkMode.SELF:
            domain, service, field = "select", "select_option", "option"
        elif (
            p.setting in _HARD_LIMIT
            and type(p.value) is int
            and 0 <= p.value <= _HARD_LIMIT[p.setting]
        ):
            domain, service, field = "number", "set_value", "value"
        else:
            raise HomeAssistantError("Unsupported native Marstek command")
        await self._hass.services.async_call(
            domain, service, {"entity_id": entity, field: p.value}, blocking=True, context=context
        )

    async def write_top_up(
        self,
        key: str,
        controls: TopUpControls,
        entity: str,
        service: str,
        *,
        charge_w: int = DEFAULT_TOP_UP_POWER_W,
        restore_from: int | None = None,
        handover_context: Context | None = None,
        goal_soc: int | None = None,
        **data: Any,
    ) -> None:
        """Only the validated top-up charge override may use these force controls."""
        try:
            charge_w = NUMBERS[TOP_UP_POWER].validate(charge_w)
        except (ValueError, TypeError) as err:
            raise HomeAssistantError("Invalid top-up charging power") from err
        allowed = (
            (controls.control, "turn_on", {}),
            (controls.control, "turn_off", {}),
            (controls.power, "set_value", {"value": charge_w}),
            (controls.mode, "select_option", {"option": "standby"}),
        )
        current = self._telemetry.top_up_controls().get(key)
        if (
            current is None
            or (current.control, current.power, current.mode, current.charge_limit)
            != (controls.control, controls.power, controls.mode, controls.charge_limit)
            or entity == controls.soc_target and current.soc_target != controls.soc_target
        ):
            raise HomeAssistantError("Unsupported or changed Marstek top-up binding")
        allowed_soc = False
        if entity == controls.soc_target and service == "set_value":
            now = dt_util.utcnow()
            native = top_up_soc_range(self._hass, controls, now)
            rs485 = fresh_state(self._hass, controls.control, now, TOP_UP_MAX_AGE)
            force = fresh_state(self._hass, controls.mode, now, TOP_UP_MAX_AGE)
            unit = next((b for b in self._telemetry.batteries(now) if b.key == key), None)
            allowed_soc = (
                type(goal_soc) is int and 10 <= goal_soc <= 100
                and data == {"value": goal_soc}
                and type(data.get("value")) is int
                and native is not None and native.accepts(goal_soc)
                and rs485 is not None and rs485.state == "on"
                and force is not None and force.state == "standby"
                and unit is not None and unit.mode is WorkMode.SELF
                and unit.soc is not None and unit.soc < goal_soc
                and unit.ac is not None and unit.ac.is_fresh(now, TOP_UP_MAX_AGE)
                and abs(unit.ac.value) <= IDLE_W and unit.max_discharge_w == 0
                and unit.max_charge_w is not None and 0 < unit.max_charge_w <= charge_w
            )
        allowed_handover = False
        if handover_context is not None:
            now = dt_util.utcnow()
            unit = next((b for b in self._telemetry.batteries(now) if b.key == key), None)
            force = fresh_state(self._hass, controls.mode, now, TOP_UP_MAX_AGE)
            mode = fresh_state(
                self._hass, self._telemetry.control_entity(key, Setting.MODE), now, TOP_UP_MAX_AGE
            )
            allowed_handover = (
                entity == self._telemetry.control_entity(key, Setting.MODE)
                and service == "select_option"
                and unit is not None
                and unit.ac is not None
                and unit.ac.is_fresh(now, TOP_UP_MAX_AGE)
                and abs(unit.ac.value) <= IDLE_W
                and unit.max_discharge_w == 0
                and force is not None
                and force.state == "standby"
                # Some firmware needs an explicit same-mode write to release
                # RS485. Recovery may also leave Manual, but must never enter it.
                and unit.mode in {WorkMode.SELF, WorkMode.MANUAL}
                and mode is not None and mode.state == unit.mode.value
                and data == {"option": WorkMode.SELF.value}
            )
        allowed_limit = False
        if entity == controls.charge_limit and service == "set_value":
            value = data.get("value")
            now = dt_util.utcnow()
            rs485 = fresh_state(self._hass, controls.control, now, TOP_UP_MAX_AGE)
            unit = next((b for b in self._telemetry.batteries(now) if b.key == key), None)
            allowed_limit = (
                type(value) is int
                and rs485 is not None
                and rs485.state == "off"
                and unit is not None
                and unit.mode is WorkMode.SELF
                and unit.ac is not None
                and unit.ac.is_fresh(now, TOP_UP_MAX_AGE)
                and unit.ac.value >= -IDLE_W
                and unit.capabilities.charge_w is not None
                and unit.capabilities.charge_w.accepts(value)
                and (
                    0 < value <= charge_w
                    and restore_from is None
                    or restore_from == charge_w
                    and unit.max_charge_w == restore_from
                    and charge_w < value <= SOLAR_LIMIT_W
                )
            )
        permitted = (
            allowed_handover
            if handover_context is not None
            else (entity, service, data) in allowed or allowed_limit or allowed_soc
        )
        if not permitted:
            raise HomeAssistantError("Unsupported or changed Marstek top-up binding")
        domain = entity.split(".", 1)[0]
        await self._hass.services.async_call(
            domain,
            service,
            {"entity_id": entity, **data},
            blocking=True,
            context=handover_context or Context(),
        )


@dataclass(frozen=True, slots=True)
class Pending:
    """A proposed write and the baseline that must still hold before sending it."""

    proposal: Proposal
    scope: Control
    before: int | float | WorkMode
    signature: tuple
    entity: str
    clock: datetime
    external_version: int = 0


class NativeExecutor:
    """Execute one native setting change at a time and confirm fresh readback.

    Tracks armed scopes, expected settings and a persistent command journal.
    Uncertain writes require reconciliation rather than blind replay or rollback;
    OffPeakTopUp manages its own charging and release retries separately.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        adapter: MarstekServiceAdapter,
        frame: Callable[[datetime], FleetSnapshot],
        candidate: Callable[[FleetSnapshot], Candidate | None],
        changed: Callable[[], None],
        *,
        automatic_management: Callable[[], bool] = lambda: False,
    ) -> None:
        self._hass = hass
        self._adapter = adapter
        self._frame = frame
        self._candidate = candidate
        self._changed = changed
        self._automatic_management = automatic_management
        self._store = Store[dict[str, Any]](
            hass, 1, f"hems.{entry_id}.native_pending", atomic_writes=True
        )
        self.armed: dict[str, frozenset[Control]] = {}
        self.owned_stops: dict[str, int] = {}
        self.owned_capacity: set[str] = set()
        self.status: dict[str, str] = {}
        self.last_confirmed: dict[str, dict] = {}
        self._expected: dict[str, tuple] = {}
        self._external_versions: dict[str, int] = {}
        self._pending: Pending | None = None
        self._journal: dict | None = None
        self._task: asyncio.Task | None = None
        self._settle_until: datetime | None = None
        self._context: Context | None = None
        self._closed = False

    async def async_load(self) -> None:
        self._journal = await self._store.async_load() or None
        if self._journal and isinstance(key := self._journal.get("battery"), str):
            self.status[key] = "restart_reconciliation_required"

    async def _save_verified(self, record: dict) -> None:
        # HA Store can log and swallow a filesystem error. Require read-back before sending.
        if self._hass.is_stopping:
            raise HomeAssistantError("Home Assistant is stopping")
        await self._store.async_save(record)
        if self._hass.is_stopping or (await self._store.async_load() or {}) != record:
            raise HomeAssistantError("Native command journal could not be verified")

    @property
    def active(self) -> bool:
        return bool(self.armed)

    @property
    def busy(self) -> bool:
        return self._task is not None or self._journal is not None

    @property
    def discharge_request(self) -> Proposal | None:
        pending = self._pending
        if pending and pending.proposal.setting is Setting.DISCHARGE_W:
            return pending.proposal
        return None

    @property
    def needs_reconciliation(self) -> bool:
        return self._journal is not None and self._pending is None

    def arm(self, key: str, scope: Control, proof: Permission) -> None:
        if self._closed or self._task is not None or not proof.allows(scope):
            raise HomeAssistantError(
                "Control is busy or the independent commissioning checks are incomplete"
            )
        if self._journal is not None:
            raise HomeAssistantError(
                "Acknowledge the uncertain native command after checking the device"
            )
        now = dt_util.utcnow()
        s = self._frame(now)
        unit = next((b for b in s.batteries if b.key == key), None)
        if (
            unit is None
            or unit.ac is None
            or unit.mode is None
            or unit.soc is None
            or unit.max_charge_w is None
            or unit.max_discharge_w is None
        ):
            raise HomeAssistantError("Fresh native mode, SOC, AC and cap readbacks are required")
        if scope is not Control.MODE and unit.mode is not WorkMode.SELF:
            raise HomeAssistantError("Unit must already be in native Self Consumption")
        if proof.owner_ordinary_cap and (
            not unit.capabilities.self_mode
            or (limit := unit.capabilities.discharge_w) is None
            or not limit.accepts(0)
        ):
            raise HomeAssistantError("Native discharge setting must offer a 0 W request")
        if scope is Control.MODE and (
            unit.mode is not WorkMode.MANUAL
            or unit.max_charge_w != 0
            or unit.max_discharge_w != 0
            or abs(unit.ac.value) > _AC_TOLERANCE_W
        ):
            raise HomeAssistantError(
                "Return requires idle Manual with both verified native caps at zero"
            )
        if key in self.armed and _signature(unit) != self._expected.get(key):
            if not self._automatic_management():
                self.disarm(key, reason="external_change_disarmed")
                raise HomeAssistantError("The native baseline changed; inspect it before re-arming")
        required = {
            Control.DISCHARGE: (Setting.DISCHARGE_W,),
            Control.CAPACITY: (Setting.DISCHARGE_W,),
            Control.CHARGE: (Setting.CHARGE_W, Setting.CHARGE_SOC),
            Control.MODE: (Setting.MODE,),
            Control.RESERVE: (
                (Setting.DISCHARGE_SOC,)
                if proof.native_discharge_soc and unit.discharge_cutoff is not None
                else (Setting.DISCHARGE_W,)
            ),
        }[scope]
        if any(self._adapter.target(Proposal(key, setting, None)) is None for setting in required):
            raise HomeAssistantError("Required native Marstek setting or HA service is unavailable")
        if (
            scope is Control.RESERVE
            and required == (Setting.DISCHARGE_W,)
            and not (proof.self_discharge and proof.zero_discharge and proof.unit_discharge_w)
        ):
            raise HomeAssistantError("No verified native cutoff or discharge-stop fallback")
        self.armed[key] = self.armed.get(key, frozenset()) | {scope}
        self._expected[key] = _signature(unit)
        self.status[key] = "armed"
        self._changed()

    async def async_acknowledge(self, key: str) -> None:
        """UI acknowledgment after independent reconciliation, never an actuation or re-arm."""
        if self._task is not None or not self._journal or self._journal.get("battery") != key:
            raise HomeAssistantError("No reconciliable command for this battery")
        now = dt_util.utcnow()
        try:
            p = Proposal(key, Setting(self._journal["setting"]), None)
        except (KeyError, ValueError) as err:
            raise HomeAssistantError("Native command journal is invalid") from err
        if not self._adapter.read(p, now):
            raise HomeAssistantError("Fresh readback required before acknowledging")
        await self._save_verified({})
        self._journal = None
        self.status[key] = "reconciled_disarmed"
        self._changed()

    def disarm(self, key: str, scope: Control | None = None, *, reason: str = "disarmed") -> None:
        remaining = self.armed.get(key, frozenset()) - {scope} if scope else frozenset()
        if remaining:
            self.armed[key] = remaining
        else:
            self.armed.pop(key, None)
            self._expected.pop(key, None)
        if scope in {None, Control.RESERVE}:
            self.owned_stops.pop(key, None)
        if scope in {None, Control.CAPACITY}:
            self.owned_capacity.discard(key)
        self.status[key] = reason
        self._changed()

    def observed_change(self, change: NativeSettingChange, context: Context) -> bool:
        key = change.battery
        if key not in self.armed:
            return False
        p = self._pending
        own = (
            p is not None
            and self._context is not None
            and p.proposal.battery == key
            and p.proposal.setting == change.setting
            and p.proposal.value == change.current
            and (
                context.id == self._context.id
                or context.parent_id == self._context.id
                or (context.user_id is None and context.parent_id is None)
            )
        )
        if not own:
            if self._automatic_management():
                self._external_versions[key] = self._external_versions.get(key, 0) + 1
                self.status[key] = "reconciling_settings"
                if change.setting is Setting.DISCHARGE_W:
                    self.owned_stops.pop(key, None)
                    self.owned_capacity.discard(key)
            else:
                self.disarm(key, reason="external_change_disarmed")
        return bool(
            own and (context.id == self._context.id or context.parent_id == self._context.id)
        )

    def observe(
        self,
        s: FleetSnapshot,
        *,
        temporary_charge_limit: tuple[str, int, int] | None = None,
        temporary_manual_battery: str | None = None,
    ) -> None:
        if self._closed or self._journal is not None or self._task is not None or not self.active:
            return
        for b in s.batteries:
            if b.key not in self.armed:
                continue
            expected = self._expected.get(b.key)
            if (
                b.key == temporary_manual_battery
                and b.mode is WorkMode.MANUAL
                and expected is not None
                and expected[-1] is WorkMode.SELF
            ):
                b = replace(b, mode=WorkMode.SELF)
            if (
                temporary_charge_limit is not None
                and expected is not None
                and b.key == temporary_charge_limit[0]
                and b.max_charge_w == temporary_charge_limit[2]
                and expected[0] == temporary_charge_limit[1]
            ):
                b = replace(b, max_charge_w=temporary_charge_limit[1])
            if (
                b.ac is None
                or b.soc is None
                or b.mode is None
                or (b.max_charge_w is None or b.max_discharge_w is None)
            ):
                if self._automatic_management():
                    self.status[b.key] = "waiting_for_readings"
                else:
                    self.disarm(b.key, reason="native_telemetry_lost_disarmed")
            elif _signature(b) != expected:
                if self._automatic_management():
                    self._expected[b.key] = _signature(b)
                    self.status[b.key] = "reconciling_settings"
                else:
                    self.disarm(b.key, reason="external_change_disarmed")
            elif self.status.get(b.key) == "waiting_for_readings":
                self.status[b.key] = "armed"
        if not self.active or (candidate := self._candidate(s)) is None:
            return
        p, scope = candidate
        is_reserve_stop = (
            p.setting is Setting.DISCHARGE_W and p.value == 0 and scope is Control.RESERVE
        )
        if self._settle_until is not None and s.now < self._settle_until and not is_reserve_stop:
            return
        unit = next((b for b in s.batteries if b.key == p.battery), None)
        if unit is None or p.setting not in _SCOPE[scope] or p.value is None:
            return
        before = getattr(unit, _ATTR[p.setting])
        target = self._adapter.target(p)
        if before is None or target is None or before == p.value:
            return
        self._pending = Pending(p, scope, before, _signature(unit), target, s.now,
                                self._external_versions.get(p.battery, 0))
        self._task = self._hass.async_create_background_task(
            self._execute(self._pending), "HEMS native Marstek command"
        )

    def _still_armed(self, pending: Pending) -> bool:
        return not self._closed and pending.scope in self.armed.get(pending.proposal.battery, ())

    async def _execute(self, pending: Pending) -> None:
        p = pending.proposal
        key = p.battery
        journal = {
            "battery": key,
            "setting": p.setting,
            "before": pending.before,
            "requested": p.value,
        }
        try:
            self.status[key] = "prechecking"
            self._journal = journal
            await self._save_verified(journal)
            now = dt_util.utcnow()
            s = self._frame(now)
            unit = next((b for b in s.batteries if b.key == key), None)
            old = self._adapter.read(p, now)
            if (
                not self._still_armed(pending)
                or now < pending.clock
                or now - pending.clock > _DRIVER_ECHO
                or unit is None
                or _signature(unit) != pending.signature
                or old is None
                or old.value != pending.before
                or self._candidate(s) != (p, pending.scope)
            ):
                await self._save_verified({})
                self._journal = None
                self._settle_until = now + _DWELL
                if self._still_armed(pending):
                    if self._automatic_management():
                        if unit is not None:
                            self._expected[key] = _signature(unit)
                        self.status[key] = "reconciling_settings"
                    else:
                        self.disarm(key, reason="precondition_changed_disarmed")
                return
            self.status[key] = "awaiting_readback"
            self._context = Context()
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._adapter.write(p, pending.entity, self._context)
            after = dt_util.utcnow()
            async with asyncio.timeout(_READ_TIMEOUT):
                while True:
                    now = dt_util.utcnow()
                    if now < after or not self._still_armed(pending):
                        raise HomeAssistantError("Native ownership changed during write")
                    s = self._frame(now)
                    unit = next((b for b in s.batteries if b.key == key), None)
                    read = self._adapter.read(p, now)
                    if (
                        unit is None
                        or unit.ac is None
                        or read is None
                        or self._adapter.target(p) != pending.entity
                    ):
                        raise HomeAssistantError("Native readback lost")
                    expected = list(pending.signature)
                    expected[list(_ATTR).index(p.setting)] = p.value
                    signature = _signature(unit)
                    changed = any(
                        signature[i] != value for i, value in enumerate(pending.signature)
                        if i != list(_ATTR).index(p.setting)
                    )
                    if signature not in (pending.signature, tuple(expected)) and not self._automatic_management():
                        raise HomeAssistantError("Another native setting changed during write")
                    if read.reported_at > after + _DRIVER_ECHO:
                        external_edit = self._external_versions.get(key, 0) > pending.external_version
                        if self._automatic_management() and (changed or external_edit):
                            # The write completed and fresh telemetry establishes the new
                            # baseline. Replan instead of replaying the obsolete request.
                            if unit.ac.reported_at > after + _DRIVER_ECHO:
                                await self._save_verified({})
                                self._journal = None
                                self._expected[key] = _signature(unit)
                                self.status[key] = "reconciling_settings"
                                self.owned_stops.pop(key, None)
                                self.owned_capacity.discard(key)
                                return
                            await asyncio.sleep(0.5)
                            continue
                        if read.value != p.value:
                            raise HomeAssistantError("Settled device readback disagrees")
                        elif signature == tuple(expected) and self._confirmed_power(p, unit, after):
                            break
                    await asyncio.sleep(0.5)
            await self._save_verified({})
            self._journal = None
            if self._still_armed(pending):
                self._expected[key] = tuple(expected)
                self.status[key] = "confirmed"
                self.last_confirmed[key] = {
                    "setting": p.setting,
                    "previous": pending.before,
                    "value": p.value,
                    "confirmed_at": now.isoformat(),
                }
                if p.setting is Setting.DISCHARGE_W:
                    if pending.scope is Control.RESERVE and p.value == 0:
                        self.owned_stops[key] = int(pending.before)
                    elif p.value > 0:
                        self.owned_stops.pop(key, None)
                    if pending.scope is Control.CAPACITY and p.value > 0:
                        self.owned_capacity.add(key)
                    elif p.value == 0:
                        self.owned_capacity.discard(key)
        except asyncio.CancelledError:
            self.disarm(key, reason="interrupted_reconciliation_required")
            raise
        except Exception as err:
            for other in tuple(self.armed.keys() - {key}):
                self.disarm(other, reason="site_reconciliation_required")
            self.disarm(key, reason="command_uncertain_reconciliation_required")
            _LOGGER.warning(
                "Native Marstek command unconfirmed (%s); no retry or rollback", type(err).__name__
            )
        finally:
            self._pending = self._task = self._context = None
            current = dt_util.utcnow()
            self._settle_until = max(pending.clock, current) + _DWELL
            self._changed()

    @staticmethod
    def _confirmed_power(p: Proposal, unit: Battery, after: datetime) -> bool:
        if unit.ac.reported_at <= after + _DRIVER_ECHO:
            return False
        w = unit.ac.value
        if p.setting is Setting.DISCHARGE_W:
            return w <= p.value + DISCHARGE_STOP_TOLERANCE_W
        if p.setting is Setting.CHARGE_W:
            return -w <= p.value + _AC_TOLERANCE_W
        if p.setting is Setting.MODE:
            return abs(w) <= _AC_TOLERANCE_W and unit.max_charge_w == unit.max_discharge_w == 0
        return True

    def close(self) -> None:
        self._closed = True
        self.armed.clear()
        if self._task is not None:
            self._task.cancel()

    async def async_close(self) -> None:
        task = self._task
        self.close()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
