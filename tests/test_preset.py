"""Preset behavior tests with a small in-memory HA service/event boundary.

Run with: python3 -m unittest discover -s tests -p 'test_preset.py' -v
These tests execute the real integration module without a Home Assistant install.
"""

from __future__ import annotations

import asyncio
import importlib
from enum import IntFlag, StrEnum
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


class State:
    def __init__(self, state: str) -> None:
        self.state = state


class ClimateEntity:
    async def async_added_to_hass(self):
        pass

    def async_on_remove(self, callback):
        self.remove_callback = callback

    def async_write_ha_state(self):
        pass


class HVACMode(StrEnum):
    HEAT = "heat"
    OFF = "off"


class HVACAction(StrEnum):
    HEATING = "heating"
    PREHEATING = "preheating"
    IDLE = "idle"
    OFF = "off"


class ClimateEntityFeature(IntFlag):
    TARGET_TEMPERATURE = 1
    PRESET_MODE = 2
    TURN_ON = 4
    TURN_OFF = 8


def track_state_change(hass, entity_ids, callback):
    hass.listeners.append((set(entity_ids), callback))
    return lambda: hass.listeners.remove((set(entity_ids), callback))


def load_climate_module():
    """Stub HA imports only; test the production climate implementation."""
    modules = {
        name: ModuleType(name)
        for name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.climate",
            "homeassistant.components.climate.const",
            "homeassistant.const",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.config_validation",
            "homeassistant.helpers.entity_platform",
            "homeassistant.helpers.event",
            "homeassistant.helpers.typing",
        )
    }
    climate = modules["homeassistant.components.climate"]
    climate.PLATFORM_SCHEMA = MagicMock()
    climate.ClimateEntity = ClimateEntity
    constants = modules["homeassistant.components.climate.const"]
    constants.ClimateEntityFeature = ClimateEntityFeature
    constants.HVACAction = HVACAction
    constants.HVACMode = HVACMode
    for name, value in {
        "ATTR_ENTITY_ID": "entity_id",
        "ATTR_TEMPERATURE": "temperature",
        "CONF_NAME": "name",
        "CONF_UNIQUE_ID": "unique_id",
        "STATE_ON": "on",
        "STATE_UNAVAILABLE": "unavailable",
        "STATE_UNKNOWN": "unknown",
    }.items():
        setattr(modules["homeassistant.const"], name, value)
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.core"].State = State
    validation = modules["homeassistant.helpers.config_validation"]
    validation.string = str
    validation.entity_id = str
    modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    modules["homeassistant.helpers.event"].async_track_state_change_event = track_state_change
    modules["homeassistant.helpers.typing"].ConfigType = dict
    modules["homeassistant.helpers.typing"].DiscoveryInfoType = dict
    modules["voluptuous"] = MagicMock()
    package = ModuleType("floor_heat_proxy_test")
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "floor_heat_proxy")
    ]
    modules[package.__name__] = package
    with patch.dict(sys.modules, modules):
        return importlib.import_module("floor_heat_proxy_test.climate")


CLIMATE = load_climate_module()
PRESET = "input_select.test_preset"
TARGET = "input_number.test_target"


class FakeHass:
    def __init__(self):
        self.states = {PRESET: State("none"), TARGET: State("20.5")}
        self.is_running = True
        self.listeners = []
        self.tasks = set()
        self.calls = []
        self.before_number_write = None
        self.services = SimpleNamespace(async_call=self.async_call)

    def set_state(self, entity_id, value, *, force=False):
        old_state = self.states.get(entity_id)
        if old_state is not None and old_state.state == value and not force:
            return old_state
        new_state = State(value)
        self.states[entity_id] = new_state
        event = SimpleNamespace(data={
            "entity_id": entity_id,
            "old_state": old_state,
            "new_state": new_state,
        })
        for entity_ids, callback in self.listeners:
            if entity_id in entity_ids:
                task = asyncio.create_task(callback(event))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
        return new_state

    async def async_call(self, domain, service, data, *, blocking):
        assert blocking
        self.calls.append((domain, service, data))
        if service == "select_option":
            self.set_state(data["entity_id"], data["option"])
        elif service == "set_value":
            if self.before_number_write is not None:
                await self.before_number_write(data["value"])
            self.set_state(data["entity_id"], str(data["value"]))
        else:
            raise AssertionError(f"Unexpected service: {domain}.{service}")

    async def flush(self):
        while self.tasks:
            await asyncio.gather(*tuple(self.tasks))

    @property
    def written_temperatures(self):
        return [data["value"] for _, service, data in self.calls if service == "set_value"]


class PresetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = FakeHass()
        config = {
            "name": "Test room",
            "unique_id": "test_room",
            "temperature_sensor": "sensor.test_temperature",
            "target_temperature_entity": TARGET,
            "enabled_entity": "input_boolean.test_enabled",
            "preset_entity": PRESET,
            "predicted_temperature_entity": "sensor.test_predicted_temperature",
            "heat_demand_entity": "binary_sensor.test_heat_demand",
            "hvac_action_entity": "sensor.test_hvac_action",
            "valve_switch_entity": "switch.test_valve",
            "sensor_valid_entity": "binary_sensor.test_sensor_valid",
            "preset_temperatures": {"away": 22.0, "comfort": 24.5, "home": 23.0},
        }
        self.entity = CLIMATE.FloorHeatProxyClimate(self.hass, config)
        await self.entity.async_added_to_hass()

    async def asyncTearDown(self):
        await self.hass.flush()

    async def test_climate_selection_uses_room_mapping_once(self):
        await self.entity.async_set_preset_mode("away")
        await self.hass.flush()
        self.assertEqual(self.hass.states[PRESET].state, "away")
        self.assertEqual(self.entity.target_temperature, 22.0)
        self.assertEqual(self.hass.written_temperatures, [22.0])

    async def test_control_ready_requires_a_finite_prediction(self):
        self.hass.set_state('switch.test_valve', 'off')
        self.hass.set_state('binary_sensor.test_sensor_valid', 'on')
        for value in ('unknown', 'unavailable', 'nan', 'inf', '-inf'):
            self.hass.set_state('sensor.test_predicted_temperature', value)
            await self.hass.flush()
            attrs = self.entity.extra_state_attributes
            self.assertFalse(attrs['prediction_available'])
            self.assertFalse(attrs['control_ready'])
        self.hass.set_state('sensor.test_predicted_temperature', '22.2')
        await self.hass.flush()
        self.assertTrue(self.entity.extra_state_attributes['control_ready'])

    async def test_nonfinite_temperature_is_not_displayed_as_a_number(self):
        for value in ('nan', 'inf', '-inf'):
            self.hass.set_state('sensor.test_temperature', value)
            await self.hass.flush()
            self.assertIsNone(self.entity.current_temperature)

    async def test_direct_helper_selection_uses_same_room_mapping(self):
        self.hass.set_state(PRESET, "comfort")
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 24.5)
        self.assertEqual(self.hass.written_temperatures, [24.5])

    async def test_explicit_reselection_reapplies_manual_target(self):
        await self.entity.async_set_preset_mode("away")
        await self.hass.flush()
        await self.entity.async_set_temperature(temperature=20.0)
        await self.entity.async_set_preset_mode("away")
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 22.0)
        self.assertEqual(self.hass.written_temperatures, [22.0, 20.0, 22.0])

    async def test_none_preserves_manual_target_for_both_entrypoints(self):
        await self.entity.async_set_preset_mode("away")
        await self.hass.flush()
        self.hass.set_state(PRESET, "none")
        await self.hass.flush()
        await self.entity.async_set_temperature(temperature=20.0)
        await self.entity.async_set_preset_mode("none")
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 20.0)
        self.assertEqual(self.hass.written_temperatures, [22.0, 20.0])

    async def test_missing_preset_mapping_preserves_target(self):
        self.hass.set_state(PRESET, "sleep")
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 20.5)
        self.assertEqual(self.hass.written_temperatures, [])

    async def test_startup_and_restore_preserve_manual_target(self):
        for old_state in (None, State("unknown"), State("unavailable")):
            with self.subTest(old_state=None if old_state is None else old_state.state):
                self.hass.states.pop(PRESET, None)
                if old_state is not None:
                    self.hass.states[PRESET] = old_state
                self.hass.set_state(PRESET, "away")
                await self.hass.flush()
                self.assertEqual(self.entity.target_temperature, 20.5)
        self.hass.is_running = False
        self.hass.set_state(PRESET, "comfort")
        await self.hass.flush()
        self.hass.is_running = True
        self.assertEqual(self.entity.target_temperature, 20.5)
        self.assertEqual(self.hass.written_temperatures, [])

    async def test_unchanged_state_attributes_do_not_reset_manual_target(self):
        await self.entity.async_set_preset_mode("away")
        await self.hass.flush()
        await self.entity.async_set_temperature(temperature=20.0)
        self.hass.set_state(PRESET, "away", force=True)
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 20.0)
        self.assertEqual(self.hass.written_temperatures, [22.0, 20.0])

    async def test_queued_stale_helper_events_are_skipped(self):
        async with self.entity._preset_write_lock:
            self.hass.set_state(PRESET, "away")
            self.hass.set_state(PRESET, "comfort")
            await asyncio.sleep(0)
        await self.hass.flush()
        self.assertEqual(self.entity.target_temperature, 24.5)
        self.assertEqual(self.hass.written_temperatures, [24.5])

    async def test_new_helper_selection_wins_during_inflight_write(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def block_first_write(value):
            if value == 22.0:
                started.set()
                await release.wait()

        self.hass.before_number_write = block_first_write
        first = asyncio.create_task(self.entity.async_set_preset_mode("away"))
        await started.wait()
        self.hass.set_state(PRESET, "comfort")
        release.set()
        await first
        await self.hass.flush()
        self.assertEqual(self.hass.states[PRESET].state, "comfort")
        self.assertEqual(self.entity.target_temperature, 24.5)
        self.assertEqual(self.hass.written_temperatures, [22.0, 24.5])

    async def test_concurrent_climate_selections_leave_latest_target(self):
        await asyncio.gather(
            self.entity.async_set_preset_mode("away"),
            self.entity.async_set_preset_mode("home"),
            self.entity.async_set_preset_mode("comfort"),
        )
        await self.hass.flush()
        self.assertEqual(self.hass.states[PRESET].state, "comfort")
        self.assertEqual(self.entity.target_temperature, 24.5)

    async def test_invalid_preset_has_no_side_effects(self):
        with self.assertRaises(ValueError):
            await self.entity.async_set_preset_mode("invalid")
        self.assertEqual(self.hass.calls, [])


if __name__ == "__main__":
    unittest.main()
