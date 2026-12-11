"""Minimal Home Assistant boundaries for tests; battery control classes remain real."""

from contextlib import contextmanager
from datetime import UTC, datetime
import sys
from types import ModuleType
from uuid import uuid4


class HomeAssistantError(Exception):
    pass


@contextmanager
def home_assistant_boundaries():
    modules = {}
    for name in (
        'homeassistant', 'homeassistant.core', 'homeassistant.const',
        'homeassistant.exceptions', 'homeassistant.helpers',
        'homeassistant.helpers.storage', 'homeassistant.helpers.device_registry',
        'homeassistant.helpers.event', 'homeassistant.helpers.update_coordinator',
        'homeassistant.helpers.entity_registry', 'homeassistant.util', 'homeassistant.util.dt',
    ):
        modules[name] = ModuleType(name)

    class Context:
        def __init__(self, *, user_id=None, parent_id=None):
            self.id = uuid4().hex
            self.user_id = user_id
            self.parent_id = parent_id

    class Store:
        @classmethod
        def __class_getitem__(cls, key):
            return cls

        def __init__(self, *args, **kwargs):
            self.value = None

        async def async_load(self):
            return self.value

        async def async_save(self, value):
            self.value = value

        def async_delay_save(self, data_func, delay):
            self.value = data_func()

    class DataUpdateCoordinator:
        @classmethod
        def __class_getitem__(cls, key):
            return cls

        def __init__(self, hass, logger, *, config_entry, **kwargs):
            self.hass = hass
            self.config_entry = config_entry
            self.data = None

        def async_set_updated_data(self, data):
            self.data = data

    modules['homeassistant.core'].Context = Context
    modules['homeassistant.core'].HomeAssistant = object
    modules['homeassistant.core'].State = object
    modules['homeassistant.core'].Event = object
    modules['homeassistant.core'].EventStateChangedData = dict
    modules['homeassistant.core'].callback = lambda function: function
    modules['homeassistant.exceptions'].HomeAssistantError = HomeAssistantError
    for name, value in {'ATTR_UNIT_OF_MEASUREMENT': 'unit_of_measurement',
                        'STATE_UNAVAILABLE': 'unavailable', 'STATE_UNKNOWN': 'unknown'}.items():
        setattr(modules['homeassistant.const'], name, value)
    modules['homeassistant.helpers.storage'].Store = Store
    modules['homeassistant.helpers.update_coordinator'].DataUpdateCoordinator = DataUpdateCoordinator
    modules['homeassistant.helpers.event'].async_track_state_change_event = lambda *args: lambda: None
    modules['homeassistant.helpers.event'].async_track_time_interval = lambda *args: lambda: None
    modules['homeassistant.util.dt'].utcnow = lambda: datetime.now(UTC)
    # Restore only the HA boundaries. Keep imported HEMS modules registered so
    # later test files do not create duplicate classes, adapters, or clocks.
    previous = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        yield modules
    finally:
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
