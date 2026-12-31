"""Execute the real thermal sensor/model with an in-memory HA event/storage boundary."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import importlib
import math
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


BASE_TIME = datetime(2026, 10, 21, 8, tzinfo=timezone.utc)
CONFIG = {
    "name": "floor_heat_test_model",
    "unique_id": "floor_heat_test_model",
    "temperature_sensor": "sensor.room_temperature",
    "valve_switch_entity": "switch.room_valve",
    "boiler_entity": "climate.boiler",
    "pump_entity": "switch.pump",
    "pump_signal_entity": "binary_sensor.pump_signal",
    "prediction_horizon_entity": "input_number.horizon",
    "residual_cap_entity": "input_number.residual_cap",
}
STORE_KEY = "floor_heat_proxy.floor_heat_test_model"


class State:
    def __init__(self, state, last_updated=BASE_TIME):
        self.state = state
        self.last_changed = last_updated
        self.last_updated = last_updated


class SensorEntity:
    async def async_added_to_hass(self):
        pass

    async def async_will_remove_from_hass(self):
        pass

    def async_on_remove(self, callback):
        self.remove_callbacks = getattr(self, "remove_callbacks", []) + [callback]

    def async_write_ha_state(self):
        self.writes = getattr(self, "writes", []) + [
            (self._attr_native_value, deepcopy(self.extra_state_attributes))
        ]

    @property
    def native_value(self):
        return self._attr_native_value

    @property
    def available(self):
        return self._attr_available


class FakeStore:
    def __init__(self, hass, version, key, **kwargs):
        self.hass = hass
        self.version = version
        self.key = key
        self.options = kwargs
        self.pending = None
        self.delay_calls = []
        self.save_calls = []
        self.load_calls = 0
        hass.stores.append(self)

    async def async_load(self):
        self.load_calls += 1
        if self.hass.load_error:
            raise self.hass.load_error
        return deepcopy(self.hass.storage.get(self.key))

    def async_delay_save(self, data_func, delay):
        self.delay_calls.append(delay)
        self.pending = data_func

    async def async_save(self, data):
        if self.hass.save_error:
            raise self.hass.save_error
        self.save_calls.append(deepcopy(data))
        self.hass.storage[self.key] = deepcopy(data)
        self.pending = None

    async def async_remove(self):
        self.hass.storage.pop(self.key, None)

    async def flush(self):
        if self.pending:
            await self.async_save(self.pending())


def _register(collection, item):
    collection.append(item)

    def cancel():
        if item in collection:
            collection.remove(item)

    return cancel


def track_state(hass, entity_ids, callback):
    return _register(hass.listeners, (set(entity_ids), callback))


def track_interval(hass, callback, interval):
    return _register(hass.timers, (callback, interval))


def load_sensor_module():
    """Use an isolated package name so other test modules retain their own HA stubs."""
    module_names = (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.sensor",
        "homeassistant.const",
        "homeassistant.core",
        "homeassistant.exceptions",
        "homeassistant.helpers",
        "homeassistant.helpers.config_validation",
        "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.event",
        "homeassistant.helpers.storage",
        "homeassistant.helpers.typing",
        "homeassistant.util",
        "homeassistant.util.dt",
    )
    modules = {name: ModuleType(name) for name in module_names}
    sensor = modules["homeassistant.components.sensor"]
    sensor.PLATFORM_SCHEMA = MagicMock()
    sensor.SensorEntity = SensorEntity
    sensor.SensorDeviceClass = StrEnum("SensorDeviceClass", {"TEMPERATURE": "temperature"})
    sensor.SensorStateClass = StrEnum("SensorStateClass", {"MEASUREMENT": "measurement"})
    constants = modules["homeassistant.const"]
    constants.CONF_NAME = "name"
    constants.CONF_UNIQUE_ID = "unique_id"
    constants.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    constants.STATE_ON = "on"
    constants.STATE_UNAVAILABLE = "unavailable"
    constants.STATE_UNKNOWN = "unknown"
    constants.UnitOfTemperature = SimpleNamespace(CELSIUS="°C")
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.exceptions"].HomeAssistantError = RuntimeError
    validation = modules["homeassistant.helpers.config_validation"]
    validation.string = str
    validation.entity_id = str
    modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    event = modules["homeassistant.helpers.event"]
    event.async_track_state_change_event = track_state
    event.async_track_time_interval = track_interval
    modules["homeassistant.helpers.storage"].Store = FakeStore
    modules["homeassistant.helpers.typing"].ConfigType = dict
    modules["homeassistant.helpers.typing"].DiscoveryInfoType = dict
    modules["homeassistant.util.dt"].utcnow = lambda: BASE_TIME
    vol = MagicMock()
    vol.Invalid = ValueError
    modules["voluptuous"] = vol
    package = ModuleType("floor_heat_thermal_sensor_test")
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "floor_heat_proxy")
    ]
    modules[package.__name__] = package
    with patch.dict(sys.modules, modules):
        return importlib.import_module("floor_heat_thermal_sensor_test.sensor")


SENSOR = load_sensor_module()


class FakeHass:
    def __init__(self):
        self.states = {
            CONFIG["temperature_sensor"]: State("21.0"),
            CONFIG["valve_switch_entity"]: State("off"),
            CONFIG["boiler_entity"]: State("off"),
            CONFIG["pump_entity"]: State("off"),
            CONFIG["pump_signal_entity"]: State("off"),
            CONFIG["prediction_horizon_entity"]: State("25"),
            CONFIG["residual_cap_entity"]: State("0.25"),
        }
        self.listeners = []
        self.timers = []
        self.stops = []
        self.stores = []
        self.storage = {}
        self.load_error = None
        self.save_error = None
        self.is_running = True
        self.bus = SimpleNamespace(async_listen_once=self.listen_once)
        self.services = SimpleNamespace(async_call=self.forbidden_service)

    async def forbidden_service(self, *args, **kwargs):
        raise AssertionError("A thermal observation sensor must never operate a service")

    def listen_once(self, event_type, callback):
        assert event_type == "homeassistant_stop"
        self.stops.append(callback)

        def cancel():
            # Match HA's event bus: cancelling a fired one-shot listener is an error.
            self.stops.remove(callback)

        return cancel

    async def emit(self, entity_id):
        event = SimpleNamespace(data={"entity_id": entity_id})
        for entity_ids, callback in list(self.listeners):
            if entity_id in entity_ids:
                await callback(event)

    async def tick(self, now):
        for callback, _ in list(self.timers):
            await callback(now)

    async def stop(self):
        for callback in list(self.stops):
            self.stops.remove(callback)
            await callback(SimpleNamespace())


class ThermalSensorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = BASE_TIME
        self.hass = FakeHass()
        self.time_patch = patch.object(SENSOR.dt_util, "utcnow", lambda: self.now)
        self.time_patch.start()
        self.addCleanup(self.time_patch.stop)
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)

    async def add(self):
        await self.entity.async_added_to_hass()

    async def change(self, key, value, *, updated=None):
        entity_id = CONFIG[key]
        if value is None:
            self.hass.states.pop(entity_id, None)
        else:
            self.hass.states[entity_id] = State(value, updated or self.now)
        await self.hass.emit(entity_id)

    async def minute(self, temperature="21.0"):
        self.now += timedelta(minutes=1)
        self.hass.states[CONFIG["temperature_sensor"]] = State(temperature, self.now)
        await self.hass.tick(self.now)

    async def heat(self, enabled=True):
        for key in ("valve_switch_entity", "boiler_entity", "pump_entity", "pump_signal_entity"):
            await self.change(key, "heat" if enabled and key == "boiler_entity" else "on" if enabled else "off")

    def restored_boot(self, source_state=None):
        """Seed recent nonzero trend/heat without fabricating a startup reading."""
        model = SENSOR.ThermalModel()
        for minute in range(21):
            model.update(
                (self.now + timedelta(minutes=minute - 20)).timestamp(),
                20.8 + minute / 100,
                True,
                residual_cap=1,
            )
        stored = model.export_state()
        self.hass.storage[STORE_KEY] = deepcopy(stored)
        self.hass.is_running = False
        self.hass.states[CONFIG["residual_cap_entity"]] = State("1", self.now)
        if source_state is None:
            self.hass.states.pop(CONFIG["temperature_sensor"], None)
        else:
            self.hass.states[CONFIG["temperature_sensor"]] = State(source_state, self.now)
        return stored

    async def test_initial_sample_and_bounded_diagnostics(self):
        await self.add()
        self.assertTrue(self.entity.available)
        self.assertEqual(self.entity.native_value, 21.0)
        attrs = self.entity.extra_state_attributes
        self.assertTrue(attrs["input_valid"])
        self.assertEqual(attrs["sample_count"], 1)
        self.assertIsNone(attrs["slope_10m"])
        self.assertNotIn("samples", attrs)
        self.assertNotIn("history", attrs)
        self.assertLess(len(attrs), 20)
        self.assertFalse(attrs["heating_confirmed"])

    async def test_heating_requires_all_four_real_states(self):
        await self.add()
        await self.heat()
        self.assertTrue(self.entity.extra_state_attributes["heating_confirmed"])
        for key in ("valve_switch_entity", "boiler_entity", "pump_entity", "pump_signal_entity"):
            for missing_state in ("off", "unknown", "unavailable", None):
                with self.subTest(key=key, missing_state=missing_state):
                    await self.change(key, missing_state)
                    self.assertFalse(self.entity.extra_state_attributes["heating_confirmed"])
                    self.assertTrue(self.entity.available)
                    await self.change(key, "heat" if key == "boiler_entity" else "on")

    async def test_open_valve_alone_does_not_add_residual_heat(self):
        await self.add()
        await self.change("valve_switch_entity", "on")
        for _ in range(30):
            await self.minute()
        self.assertEqual(self.entity.extra_state_attributes["residual_temperature"], 0)
        self.assertEqual(self.entity.native_value, 21.0)

    async def test_confirmed_heat_accumulates_then_decays_after_valve_closes(self):
        await self.add()
        await self.heat()
        for _ in range(30):
            await self.minute()
        heated_residual = self.entity.extra_state_attributes["residual_temperature"]
        self.assertGreater(heated_residual, 0)
        self.assertLessEqual(heated_residual, 0.25)
        await self.change("valve_switch_entity", "off")
        self.assertAlmostEqual(self.entity.extra_state_attributes["residual_temperature"], heated_residual)
        await self.minute()
        self.assertGreater(self.entity.extra_state_attributes["residual_temperature"], 0)
        self.assertLess(self.entity.extra_state_attributes["residual_temperature"], heated_residual)

    async def test_timer_samples_unchanged_temperature_without_source_freshness_reset(self):
        await self.add()
        self.now += timedelta(minutes=1)
        await self.hass.tick(self.now)
        self.assertTrue(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["source_age_seconds"], 60)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 2)
        self.now = BASE_TIME + timedelta(seconds=18001)
        await self.hass.tick(self.now)
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.native_value)
        self.assertFalse(self.entity.extra_state_attributes["input_valid"])

    async def test_cooling_requires_distinct_drops_and_expires_from_last_value_change(self):
        await self.add()
        attr = "sustained_cooling_temperature"
        await self.minute("20.9")
        await self.minute("20.90")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.8")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.8)
        self.now += timedelta(minutes=90)
        await self.change("pump_entity", "on")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.8)
        self.now += timedelta(seconds=1)
        await self.change("temperature_sensor", "20.80")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.9")
        await self.minute("20.7")
        self.assertIsNone(self.entity.extra_state_attributes[attr])

    async def test_cooling_uses_only_consecutive_changes_within_four_hours(self):
        await self.add()
        attr = "sustained_cooling_temperature"
        self.now += timedelta(hours=3)
        await self.change("temperature_sensor", "20.93")
        self.now += timedelta(hours=1, seconds=1)
        await self.change("temperature_sensor", "20.80")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.77")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.73")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.73)

    async def test_cooling_hold_restarts_only_at_a_new_lower_temperature(self):
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, dict(CONFIG, cooling_hold_minutes=20))
        await self.add()
        attr = "sustained_cooling_temperature"
        await self.minute("20.9")
        await self.minute("20.8")
        self.now += timedelta(minutes=19)
        await self.change("temperature_sensor", "20.80")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        self.now += timedelta(minutes=1)
        await self.hass.tick(self.now)
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.8)
        await self.minute("20.7")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        self.now += timedelta(minutes=20)
        await self.hass.tick(self.now)
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.7)

    async def test_invalid_and_restart_require_new_cooling_evidence(self):
        await self.add()
        attr = "sustained_cooling_temperature"
        await self.minute("20.9")
        await self.minute("20.8")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.8)
        await self.change("temperature_sensor", "unknown")
        await self.minute("20.8")
        await self.minute("20.7")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.6")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.6)
        await self.entity.async_will_remove_from_hass()
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)
        await self.add()
        await self.minute("20.6")
        await self.minute("20.5")
        self.assertIsNone(self.entity.extra_state_attributes[attr])
        await self.minute("20.4")
        self.assertEqual(self.entity.extra_state_attributes[attr], 20.4)

    async def test_invalid_or_missing_temperature_never_becomes_zero(self):
        await self.add()
        for value in (None, "unknown", "unavailable", "bad", "NaN", "inf", "-inf", "-11", "51"):
            with self.subTest(value=value):
                await self.change("temperature_sensor", value)
                self.assertFalse(self.entity.available)
                self.assertIsNone(self.entity.native_value)
        await self.change("temperature_sensor", "21")
        self.assertTrue(self.entity.available)

    async def test_future_or_naive_source_timestamp_is_unavailable(self):
        await self.add()
        for updated in (self.now + timedelta(seconds=1), self.now.replace(tzinfo=None)):
            with self.subTest(updated=updated):
                await self.change("temperature_sensor", "21", updated=updated)
                self.assertFalse(self.entity.available)
        await self.change("temperature_sensor", "21")
        self.assertTrue(self.entity.available)

    async def test_missing_startup_helper_recovers_on_its_event(self):
        self.hass.states.pop(CONFIG["prediction_horizon_entity"])
        await self.add()
        self.assertFalse(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid_parameters")
        await self.change("prediction_horizon_entity", "25")
        self.assertTrue(self.entity.available)

    async def test_invalid_parameters_fail_closed_then_recover(self):
        await self.add()
        for key in ("prediction_horizon_entity", "residual_cap_entity"):
            for invalid in (None, "unknown", "unavailable", "NaN", "inf", "-0.1", "bad"):
                with self.subTest(key=key, invalid=invalid):
                    await self.change(key, invalid)
                    self.assertFalse(self.entity.available)
                    self.assertIsNone(self.entity.native_value)
                    self.assertFalse(self.entity.extra_state_attributes["parameters_valid"])
            await self.change(key, "0")
            self.assertTrue(self.entity.available)

    async def test_missing_helper_preserves_last_valid_residual_cap(self):
        await self.add()
        await self.change("residual_cap_entity", "1")
        await self.heat()
        for _ in range(30):
            await self.minute()
        residual = self.entity.extra_state_attributes["residual_temperature"]
        self.assertGreater(residual, 0.25)
        await self.change("prediction_horizon_entity", None)
        self.assertFalse(self.entity.available)
        self.assertAlmostEqual(self.entity.extra_state_attributes["residual_temperature"], residual)
        await self.minute()
        retained = self.entity.extra_state_attributes["residual_temperature"]
        self.assertGreater(retained, 0.25)
        self.assertLess(retained, residual)

    async def test_startup_missing_helper_does_not_clip_restored_residual_cap(self):
        await self.add()
        await self.change("residual_cap_entity", "1")
        await self.heat()
        for _ in range(30):
            await self.minute()
        residual = self.entity.extra_state_attributes["residual_temperature"]
        await self.entity.async_will_remove_from_hass()
        await self.change("residual_cap_entity", None)
        self.now += timedelta(seconds=30)
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)
        await self.add()
        self.assertFalse(self.entity.available)
        self.assertTrue(self.entity.extra_state_attributes["history_restored"])
        retained = self.entity.extra_state_attributes["residual_temperature"]
        self.assertGreater(retained, 0.25)
        self.assertLess(retained, residual)

    async def test_valid_temperature_preserves_restored_trend_while_helper_loads(self):
        stored = self.restored_boot("21")
        self.hass.states.pop(CONFIG["prediction_horizon_entity"])
        await self.add()
        self.assertFalse(self.entity.available)
        self.assertIsNone(self.entity.native_value)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], len(stored["samples"]))
        self.assertGreater(self.entity.extra_state_attributes["trend_slope"], 0)
        self.assertFalse(self.entity.extra_state_attributes["heating_confirmed"])
        await self.minute("21.01")
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], len(stored["samples"]) + 1)
        self.assertFalse(self.entity.available)
        await self.change("prediction_horizon_entity", "25")
        self.assertTrue(self.entity.available)
        self.assertGreater(self.entity.extra_state_attributes["trend_slope"], 0)

    async def test_unknown_startup_source_preserves_history_without_prediction(self):
        for state in (None, "unknown", "unavailable"):
            with self.subTest(state=state):
                stored = self.restored_boot(state)
                self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)
                await self.add()
                self.assertFalse(self.entity.available)
                self.assertIsNone(self.entity.native_value)
                attrs = self.entity.extra_state_attributes
                self.assertEqual(attrs["quality"], "waiting_for_source")
                self.assertFalse(attrs["input_valid"])
                self.assertFalse(attrs["heating_confirmed"])
                self.assertEqual(attrs["sample_count"], len(stored["samples"]))
                self.assertEqual(self.entity._model.export_state()["samples"], stored["samples"])
                await self.entity.async_will_remove_from_hass()

    async def test_startup_source_recovery_keeps_real_sample_times(self):
        stored = self.restored_boot()
        await self.add()
        self.now += timedelta(minutes=1)
        await self.hass.tick(self.now)
        self.assertEqual(self.entity._model.export_state()["samples"], stored["samples"])
        self.assertLess(self.entity.extra_state_attributes["residual_temperature"], stored["residual"])
        self.now += timedelta(minutes=1)
        await self.change("temperature_sensor", "21.02")
        self.assertTrue(self.entity.available)
        samples = self.entity._model.export_state()["samples"]
        self.assertEqual(samples[:-1], stored["samples"])
        self.assertEqual(samples[-1][0], self.now.timestamp())
        self.assertGreater(self.entity.extra_state_attributes["trend_slope"], 0)

    async def test_startup_source_wait_expires_at_five_minutes(self):
        self.restored_boot()
        await self.add()
        self.now += timedelta(seconds=300)
        await self.hass.tick(self.now)
        self.assertFalse(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 0)
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid")
        await self.change("temperature_sensor", "21")
        self.assertTrue(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 1)

    async def test_known_invalid_startup_value_ends_wait_permanently(self):
        self.restored_boot()
        await self.add()
        self.now += timedelta(seconds=30)
        await self.change("temperature_sensor", "NaN")
        self.assertFalse(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 0)
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid")
        await self.change("temperature_sensor", "unknown")
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid")

    async def test_running_source_outage_invalidates_without_startup_grace(self):
        self.restored_boot()
        self.hass.is_running = True
        await self.add()
        self.assertFalse(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 0)
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid")

    async def test_outage_after_first_real_source_invalidates_even_during_boot(self):
        self.restored_boot("21")
        await self.add()
        self.assertTrue(self.entity.available)
        self.assertGreater(self.entity.extra_state_attributes["sample_count"], 1)
        await self.change("temperature_sensor", "unavailable")
        self.assertFalse(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 0)
        self.assertEqual(self.entity.extra_state_attributes["quality"], "invalid")

    async def test_delayed_save_advances_startup_cooling_without_a_sample(self):
        stored = self.restored_boot()
        await self.add()
        self.now += timedelta(seconds=45)
        await self.entity._store.flush()
        saved = self.hass.storage[STORE_KEY]
        self.assertEqual(saved["last_timestamp"], self.now.timestamp())
        self.assertEqual(saved["samples"], stored["samples"])
        self.assertEqual(saved["accepted"], stored["accepted"])
        self.assertAlmostEqual(saved["residual"], stored["residual"] * math.exp(-45 / 3600))

    async def test_stop_advances_startup_cooling_before_save(self):
        stored = self.restored_boot()
        await self.add()
        self.now += timedelta(seconds=45)
        await self.hass.stop()
        saved = self.hass.storage[STORE_KEY]
        self.assertEqual(saved["last_timestamp"], self.now.timestamp())
        self.assertEqual(saved["accepted"], stored["accepted"])
        self.assertAlmostEqual(saved["residual"], stored["residual"] * math.exp(-45 / 3600))

    async def test_repeated_restart_cannot_refresh_missing_source_history_lifetime(self):
        stored = self.restored_boot()
        for restart in range(6):
            if restart:
                self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)
            await self.add()
            self.assertFalse(self.entity.available)
            self.now += timedelta(minutes=1)
            await self.entity.async_will_remove_from_hass()
        saved = self.hass.storage[STORE_KEY]
        self.assertEqual(saved["last_timestamp"], self.now.timestamp())
        self.assertEqual(saved["samples"], [])
        self.assertIsNone(saved["accepted"])
        self.assertIsNone(saved["trend"])
        self.assertAlmostEqual(saved["residual"], stored["residual"] * math.exp(-6 / 60))

    async def test_one_subscription_per_dependency_and_sixty_second_timer(self):
        await self.add()
        await self.add()
        self.assertEqual(len(self.hass.listeners), 1)
        self.assertEqual(len(self.hass.timers), 1)
        self.assertEqual(self.hass.timers[0][1], timedelta(seconds=60))
        self.assertEqual(len(self.hass.stops), 1)
        self.assertEqual(self.entity._store.load_calls, 1)
        count = len(self.entity.writes)
        await self.hass.emit("sensor.unrelated")
        self.assertEqual(len(self.entity.writes), count)
        await self.change("prediction_horizon_entity", "15")
        self.assertEqual(len(self.entity.writes), count + 1)

    async def test_delay_save_is_bounded_under_frequent_events(self):
        await self.add()
        store = self.entity._store
        for second in range(1, 25):
            self.now = BASE_TIME + timedelta(seconds=second)
            await self.change("temperature_sensor", str(21 + second / 1000))
        self.assertEqual(store.delay_calls, [30])
        await store.flush()
        self.assertIn(STORE_KEY, self.hass.storage)
        await self.change("prediction_horizon_entity", "10")
        self.assertEqual(store.delay_calls, [30, 30])
        self.assertEqual(store.version, 1)
        self.assertEqual(store.options, {
            "private": True, "atomic_writes": True, "serialize_in_event_loop": True,
        })

    async def test_remove_saves_immediately_and_detaches_all_updates(self):
        await self.add()
        await self.minute()
        count = len(self.entity.writes)
        await self.entity.async_will_remove_from_hass()
        self.assertEqual(len(self.entity._store.save_calls), 1)
        self.assertEqual(self.hass.listeners, [])
        self.assertEqual(self.hass.timers, [])
        self.assertEqual(self.hass.stops, [])
        await self.hass.emit(CONFIG["temperature_sensor"])
        await self.hass.tick(self.now)
        self.assertEqual(len(self.entity.writes), count)
        for callback in self.entity.remove_callbacks:
            callback()
        self.assertEqual(self.hass.listeners, [])

    async def test_stop_flushes_latest_history(self):
        await self.add()
        await self.minute()
        await self.hass.stop()
        self.assertEqual(len(self.entity._store.save_calls), 1)
        self.assertIsNone(self.entity._store.pending)
        self.assertEqual(self.hass.timers, [])
        self.assertEqual(self.hass.listeners, [])

    async def test_restart_restores_history_and_decay_without_new_charge(self):
        await self.add()
        await self.heat()
        for _ in range(30):
            await self.minute()
        residual = self.entity.extra_state_attributes["residual_temperature"]
        await self.entity.async_will_remove_from_hass()
        self.now += timedelta(minutes=5)
        await self.heat(False)
        await self.change("temperature_sensor", "21")
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, CONFIG)
        await self.add()
        attrs = self.entity.extra_state_attributes
        self.assertTrue(attrs["history_restored"])
        self.assertTrue(self.entity.available)
        self.assertGreater(attrs["sample_count"], 1)
        self.assertGreater(attrs["residual_temperature"], 0)
        self.assertLess(attrs["residual_temperature"], residual)
        self.assertFalse(attrs["heating_confirmed"])

    async def test_corrupt_history_is_ignored_but_live_input_stays_usable(self):
        self.hass.storage[STORE_KEY] = {"samples": "corrupted"}
        with self.assertLogs(SENSOR._LOGGER, level="WARNING"):
            await self.add()
        self.assertFalse(self.entity.extra_state_attributes["history_restored"])
        self.assertTrue(self.entity.available)
        self.assertEqual(self.entity.extra_state_attributes["sample_count"], 1)

    async def test_future_history_is_ignored(self):
        future = SENSOR.ThermalModel()
        future.update((BASE_TIME + timedelta(hours=1)).timestamp(), 21, True)
        self.hass.storage[STORE_KEY] = future.export_state()
        with self.assertLogs(SENSOR._LOGGER, level="WARNING"):
            await self.add()
        self.assertFalse(self.entity.extra_state_attributes["history_restored"])
        self.assertTrue(self.entity.available)

    async def test_storage_read_failure_still_registers_working_sensor(self):
        self.hass.load_error = OSError("disk read failed")
        with self.assertLogs(SENSOR._LOGGER, level="WARNING"):
            await self.add()
        self.assertTrue(self.entity.available)
        self.assertEqual(len(self.hass.timers), 1)

    async def test_storage_write_failure_does_not_leave_listeners_running(self):
        await self.add()
        self.hass.save_error = OSError("disk write failed")
        with self.assertLogs(SENSOR._LOGGER, level="ERROR"):
            await self.entity.async_will_remove_from_hass()
        self.assertEqual(self.hass.listeners, [])
        self.assertEqual(self.hass.timers, [])

    async def test_platform_setup_adds_one_sensor(self):
        added = []
        await SENSOR.async_setup_platform(self.hass, CONFIG, added.extend)
        self.assertEqual(len(added), 1)
        self.assertIsInstance(added[0], SENSOR.FloorHeatThermalSensor)

    def configure_comfort(self):
        config = dict(CONFIG, outdoor_temperature_entity="sensor.weather", response_lag_minutes=55,
                      target_temperature_entity="input_number.room_goal")
        self.hass.states["input_number.room_goal"] = State("22.0")
        weather = State("41")
        weather.attributes = {"unit_of_measurement": "°F"}
        self.hass.states["sensor.weather"] = weather
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, config)
        return config

    async def test_weather_is_shadow_only_and_room_reports_keep_their_own_clock(self):
        config = self.configure_comfort()
        live_config = {k: v for k, v in config.items() if k != "outdoor_temperature_entity"}
        reference = SENSOR.FloorHeatThermalSensor(self.hass, live_config)
        await reference.async_added_to_hass()
        await self.add()
        attrs = self.entity.extra_state_attributes
        self.assertEqual(attrs["comfort_forecast"]["outdoor_c"], 5.0)
        self.assertEqual(attrs["comfort_forecast"]["outdoor_status"], "valid")
        self.assertEqual(attrs["comfort_forecast"]["lower"], 21.7)
        self.assertEqual(attrs["comfort_forecast"]["upper"], 22.3)
        self.assertNotEqual(attrs["comfort_forecast"]["action"], "unavailable")
        self.assertNotIn("comfort_forecast", reference.extra_state_attributes)
        original_clock = self.now
        for minute in range(1, 41):
            self.now = original_clock + timedelta(minutes=minute)
            self.hass.states[CONFIG["temperature_sensor"]].last_reported = self.now
            if minute == 20:
                self.hass.states["sensor.weather"].state = "unavailable"
                count = len(self.entity.writes)
                await self.hass.emit("sensor.weather")
                self.assertEqual(len(self.entity.writes), count)
            await self.hass.tick(self.now)
            attrs = self.entity.extra_state_attributes
            self.assertEqual({k: v for k, v in attrs.items() if k != "comfort_forecast"},
                             reference.extra_state_attributes)
            self.assertEqual(self.entity.native_value, reference.native_value)
        shadow = attrs["comfort_forecast"]
        self.assertIsNone(shadow["outdoor_c"])
        self.assertEqual(shadow["weather"]["sample_count"], 0)
        self.assertFalse(shadow["weather"]["weather_used"])
        self.assertEqual(shadow["deficit_degree_minutes"], 0)
        self.assertEqual(self.entity._data_to_save(), reference._data_to_save())

    async def test_observer_exception_cannot_suppress_live_model_output(self):
        self.configure_comfort()
        await self.add()
        with patch.object(self.entity._comfort, "update", side_effect=ValueError("weather prediction fault")):
            with self.assertLogs(SENSOR._LOGGER, level="ERROR") as log:
                await self.minute("21.1")
                await self.minute("21.2")
            self.assertEqual(len(log.records), 1)
            self.assertTrue(self.entity.available)
            self.assertEqual(self.entity.native_value, self.entity.extra_state_attributes["phase_forecast"]["temperature"])
            self.assertEqual(self.entity.extra_state_attributes["comfort_forecast"]["reason"], "observer_error")
        await self.minute()
        self.assertNotEqual(self.entity.extra_state_attributes["comfort_forecast"]["reason"], "observer_error")

    async def test_completed_weather_windows_survive_restart_in_a_separate_store(self):
        config = self.configure_comfort()
        await self.add()
        for _ in range(61):
            await self.minute("21.0")
        count = self.entity.extra_state_attributes["comfort_forecast"]["weather"]["sample_count"]
        self.assertGreaterEqual(count, 1)
        await self.entity.async_will_remove_from_hass()
        self.assertEqual(set(self.hass.storage[STORE_KEY]) - set(self.entity._model.export_state()),
                         {"response_lag"})
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, config)
        await self.add()
        self.assertTrue(self.entity.extra_state_attributes["history_restored"])
        self.assertEqual(self.entity.extra_state_attributes["comfort_forecast"]["weather"]["sample_count"], count)
        await self.entity.async_will_remove_from_hass()
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, dict(config, outdoor_temperature_entity="sensor.other"))
        await self.add()
        self.assertEqual(self.entity.extra_state_attributes["comfort_forecast"]["weather"]["sample_count"], 0)
        self.assertTrue(self.entity.extra_state_attributes["history_restored"])

    async def test_setpoint_change_preserves_completed_weather_windows_and_discards_partial_one(self):
        config = self.configure_comfort()
        await self.add()
        for _ in range(50):
            await self.minute()
        count = lambda: self.entity.extra_state_attributes["comfort_forecast"]["weather"]["sample_count"]
        self.assertEqual(count(), 1)
        self.hass.states[config["target_temperature_entity"]] = State("21.5", self.now)
        await self.hass.emit(config["target_temperature_entity"])
        for _ in range(10):
            await self.minute()
        self.assertEqual(count(), 1)
        for _ in range(20):
            await self.minute()
        self.assertEqual(count(), 2)

    async def test_per_room_residual_cap_overrides_global_helper_and_custom_comfort_age(self):
        config = dict(
            self.configure_comfort(),
            residual_cap=0.15,
            comfort_max_report_age_seconds=7200,
        )
        self.entity = SENSOR.FloorHeatThermalSensor(self.hass, config)
        self.hass.states[CONFIG["residual_cap_entity"]] = State("0.40", self.now)
        self.hass.states[CONFIG["temperature_sensor"]] = State("21.8", self.now)
        self.hass.states[CONFIG["valve_switch_entity"]] = State("on", self.now)
        self.hass.states[CONFIG["boiler_entity"]] = State("heat", self.now)
        self.hass.states[CONFIG["pump_entity"]] = State("on", self.now)
        self.hass.states[CONFIG["pump_signal_entity"]] = State("on", self.now)
        await self.add()
        # Charge for 95 min without a room temp change: delivered heat caps at 0.15 (not 0.40),
        # so peak_close_now stays <= 21.95 < 22.0 (hold) and 95 min stays within 7200s limit.
        for _ in range(95):
            self.now += timedelta(minutes=1)
            await self.hass.tick(self.now)
        cf = self.entity.extra_state_attributes["comfort_forecast"]
        self.assertEqual(cf["action"], "hold")
        self.assertLessEqual(cf["peak_close_now"], 21.95)
        self.assertLessEqual(self.entity.extra_state_attributes["residual_temperature"], 0.15 + 1e-6)
        # Missing global residual helper does not invalidate a room with fixed residual_cap.
        await self.change("residual_cap_entity", "unavailable")
        self.assertTrue(self.entity.available)
        # Past custom 7200s limit (120 min), comfort forecast withdraws as stale_room_report.
        for _ in range(26):
            self.now += timedelta(minutes=1)
            await self.hass.tick(self.now)
        self.assertEqual(self.entity.extra_state_attributes["comfort_forecast"]["reason"], "stale_room_report")


class NumericValidationTests(unittest.TestCase):
    def test_outdoor_measurement_requires_valid_unit_and_fresh_update(self):
        now = BASE_TIME.timestamp()
        state = State("8", BASE_TIME)
        state.attributes = {"unit_of_measurement": "°C"}
        self.assertEqual(SENSOR._outdoor_reading(state, now), (8.0, "valid"))
        state.last_updated = BASE_TIME - timedelta(hours=3, seconds=1)
        state.last_reported = BASE_TIME
        self.assertEqual(SENSOR._outdoor_reading(state, now), (None, "stale"))
        state.last_updated = BASE_TIME + timedelta(seconds=1)
        self.assertEqual(SENSOR._outdoor_reading(state, now), (None, "invalid_time"))
        state.last_updated = BASE_TIME
        state.attributes = {"unit_of_measurement": "unknown"}
        self.assertEqual(SENSOR._outdoor_reading(state, now), (None, "invalid_unit"))
        state.attributes = {"unit_of_measurement": "°C"}
        state.state = "400"
        self.assertEqual(SENSOR._outdoor_reading(state, now), (None, "out_of_range"))

    def test_validated_constructor_options_are_accepted_by_model(self):
        SENSOR.ThermalModel(
            charge_minutes=SENSOR._positive_config("30"),
            decay_minutes=SENSOR._positive_config("60"),
            trend_smoothing_minutes=SENSOR._positive_config("3"),
            max_correction=SENSOR._nonnegative_config("0"),
        )

    def test_nonfinite_bool_and_invalid_config_are_rejected(self):
        for value in (None, True, False, "bad", "nan", "inf", "-inf"):
            with self.subTest(value=value):
                self.assertIsNone(SENSOR._finite_number(value))
                with self.assertRaises(ValueError):
                    SENSOR._positive_config(value)
        for value in (0, -1):
            with self.assertRaises(ValueError):
                SENSOR._positive_config(value)
        with self.assertRaises(ValueError):
            SENSOR._nonnegative_config(-0.01)
        self.assertEqual(SENSOR._nonnegative_config(0), 0)
        self.assertEqual(SENSOR._positive_config("1.5"), 1.5)


if __name__ == "__main__":
    unittest.main()
