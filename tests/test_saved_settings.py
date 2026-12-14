"""Local camera settings are saved in the entry options and survive a reload."""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from debug_tools.bootstrap import _bootstrap_integration_modules

MODULES = _bootstrap_integration_modules()
COORDINATOR = MODULES["coordinator"].CloudEdgeMeariCoordinator
_NUMBER_STUB = ModuleType("homeassistant.components.number")
_NUMBER_STUB.NumberEntity = type("NumberEntity", (), {})
_NUMBER_STUB.NumberMode = SimpleNamespace(SLIDER="slider")
_CONST_STUB = ModuleType("homeassistant.const")
_CONST_STUB.PERCENTAGE = "%"
_CONST_STUB.UnitOfTime = SimpleNamespace(SECONDS="s")
with patch.dict(sys.modules, {_NUMBER_STUB.__name__: _NUMBER_STUB, _CONST_STUB.__name__: _CONST_STUB}):
    NUMBER = importlib.import_module("custom_components.cloudplus.number")


def _coordinator(options: dict) -> COORDINATOR:
    hass = Mock()
    hass.loop.is_closed.return_value = False
    return COORDINATOR(
        hass, Mock(), {"snNum": "SN1", "_category": "snap"}, entry=SimpleNamespace(options=options)
    )


class MotionTimeoutTests(unittest.TestCase):
    def test_saved_timeout_is_restored(self) -> None:
        self.assertEqual(_coordinator({"motion_timeout": 300}).motion_timeout, 300)
        self.assertEqual(_coordinator({}).motion_timeout, 120)

    def test_number_saves_the_timeout(self) -> None:
        entry = SimpleNamespace(entry_id="test", options={"lens": 3})
        coord = _coordinator(entry.options)
        entity = NUMBER.CloudEdgeMeariMotionTimeout(coord, entry)
        entity.hass = SimpleNamespace(config_entries=Mock())
        entity.async_write_ha_state = Mock()
        asyncio.run(entity.async_set_native_value(300.0))
        entity.hass.config_entries.async_update_entry.assert_called_once_with(
            entry, options={"lens": 3, "motion_timeout": 300}
        )
        self.assertEqual(coord.motion_timeout, 300)


if __name__ == "__main__":
    unittest.main()
