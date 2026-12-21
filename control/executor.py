"""Execute and confirm one battery discharge cap change at a time."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..models.battery import (
    DISCHARGE_STOP_TOLERANCE_W, DischargeCommand, NativeSettingChange, Setting, WorkMode,
)

if TYPE_CHECKING:
    from .marstek_adapter import MarstekServiceAdapter

_LOGGER = logging.getLogger(__name__)
_WRITE_TIMEOUT = 15
_READ_TIMEOUT = 35
_DRIVER_ECHO = timedelta(seconds=4)
_DWELL = timedelta(seconds=30)


class NativeExecutor:
    """Apply a single cap and report the device outcome to the fleet."""

    def __init__(
        self,
        hass: HomeAssistant,
        adapter: MarstekServiceAdapter,
        authorized: Callable[[datetime, DischargeCommand], bool],
        completed: Callable[[DischargeCommand, bool], None],
    ) -> None:
        self._hass = hass
        self._adapter = adapter
        self._authorized = authorized
        self._completed = completed
        self.discharge_request: DischargeCommand | None = None
        self._task: asyncio.Task | None = None
        # A reload can leave a recent driver echo from the previous executor.
        self._read_after = dt_util.utcnow() + _DRIVER_ECHO
        self._settle_until = self._read_after
        self._context: Context | None = None
        self._closed = False

    @property
    def waiting_for_readbacks(self) -> bool:
        return dt_util.utcnow() < self._read_after

    @property
    def busy(self) -> bool:
        return self._task is not None or self.waiting_for_readbacks

    def observed_change(self, change: NativeSettingChange, context: Context) -> bool:
        """Attribute Home Assistant events to the write in flight for diagnostics."""
        command = self.discharge_request
        return (
            command is not None
            and self._context is not None
            and command.battery == change.battery
            and change.setting == Setting.DISCHARGE_W
            and command.watts == change.current
            and (context.id == self._context.id or context.parent_id == self._context.id)
        )

    def schedule(self, now: datetime, command: DischargeCommand, before: float) -> None:
        if (
            self._closed or self._task is not None or now < self._read_after
            or now < self._settle_until and command.watts != 0
        ):
            return
        entity = self._adapter.discharge_entity(command.battery)
        if entity is None or before == command.watts:
            return
        self.discharge_request = command
        self._task = self._hass.async_create_background_task(
            self._execute(command, before, entity), "HEMS native Marstek command"
        )

    async def _execute(self, command: DischargeCommand, before: float, entity: str) -> None:
        key, watts = command.battery, command.watts
        attempted = False
        confirmed: bool | None = None
        try:
            # Home Assistant starts tasks eagerly. Let schedule() store the task
            # and HEMS publish the household assessment before running the prechecks.
            await asyncio.sleep(0)
            now = dt_util.utcnow()
            unit = self._adapter.read_battery(key, now)
            old = self._adapter.read_discharge(key, now)
            if (
                self._closed or self._hass.is_stopping
                or unit is None or unit.ac is None or unit.ac.reported_at <= self._read_after
                or old is None or old.reported_at <= self._read_after or old.value != before
                or not self._authorized(now, command)
            ):
                return

            attempted = True
            self._context = Context()
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await self._adapter.write_discharge(key, watts, entity, self._context)
            after = dt_util.utcnow() + _DRIVER_ECHO
            async with asyncio.timeout(_READ_TIMEOUT):
                while True:
                    now = dt_util.utcnow()
                    unit = self._adapter.read_battery(key, now)
                    read = self._adapter.read_discharge(key, now)
                    if (
                        unit is None or unit.ac is None or unit.mode is not WorkMode.SELF
                        or read is None or self._adapter.discharge_entity(key) != entity
                    ):
                        raise HomeAssistantError("Native readback lost or control changed")
                    if read.reported_at > after and unit.ac.reported_at > after:
                        if read.value != watts:
                            raise HomeAssistantError("Settled device readback disagrees")
                        if unit.max_discharge_w == watts and unit.ac.value <= watts + DISCHARGE_STOP_TOLERANCE_W:
                            break
                    await asyncio.sleep(0.5)

            confirmed = True
        except Exception as err:
            self._read_after = dt_util.utcnow() + _DWELL
            confirmed = False
            _LOGGER.warning("Native Marstek limit unconfirmed (%s); waiting for fresh readings",
                            str(err) or type(err).__name__)
        finally:
            self.discharge_request = self._task = self._context = None
            if attempted:
                self._settle_until = dt_util.utcnow() + _DWELL
            if confirmed is not None:
                self._completed(command, confirmed)

    def close(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()

    async def async_close(self) -> None:
        task = self._task
        self.close()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
