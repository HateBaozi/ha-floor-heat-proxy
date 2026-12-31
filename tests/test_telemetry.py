"""Exercise the real archive manager with HA boundaries and private temp archives."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

BASE_TIME = datetime(2026, 10, 21, 16, 1, tzinfo=timezone.utc)


def _register(collection, value):
    collection.append(value)
    def remove():
        if value in collection:
            collection.remove(value)
    return remove


def load_module():
    names = ("homeassistant", "homeassistant.core", "homeassistant.helpers",
             "homeassistant.helpers.event", "homeassistant.util", "homeassistant.util.dt")
    modules = {name: ModuleType(name) for name in names}
    modules["homeassistant.core"].callback = lambda method: method
    modules["homeassistant.helpers.event"].async_track_time_interval = (
        lambda hass, method, interval: _register(hass.timers, (method, interval)))
    modules["homeassistant.util.dt"].utcnow = lambda: BASE_TIME
    package = ModuleType("floor_heat_telemetry_test")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "floor_heat_proxy")]
    modules[package.__name__] = package
    with patch.dict(sys.modules, modules):
        return importlib.import_module("floor_heat_telemetry_test.telemetry")


telemetry = load_module()


class State:
    def __init__(self, state, attributes=None, timestamp=BASE_TIME):
        self.state = state
        self.attributes = deepcopy(attributes or {})
        self.last_changed = timestamp
        self.last_updated = timestamp
        self.last_reported = timestamp


class FakeHass:
    def __init__(self, directory):
        self.directory = directory
        self.listeners = []
        self.timers = []
        self.tasks = []
        self.shutdown_jobs = []
        self.stop_listeners = []
        self.shutdown_stages = []
        self.executor_threads = []
        self.state_data = {}
        self.thread_id = threading.get_ident()
        self.states = SimpleNamespace(get=self._get)
        self.services = SimpleNamespace(async_call=self._forbid_service)
        self.config = SimpleNamespace(path=lambda name: str(Path(directory) / name),
                                      time_zone="Asia/Shanghai")
        self.bus = SimpleNamespace(async_listen=self._listen)

    def _get(self, entity):
        assert threading.get_ident() == self.thread_id, "executor read HA states"
        return self.state_data.get(entity)

    def _listen(self, event, method):
        if event == "homeassistant_stop":
            return _register(self.stop_listeners, method)
        assert event == "state_changed"
        return _register(self.listeners, method)

    def async_add_shutdown_job(self, job):
        self.shutdown_jobs.append(job)

    async def async_shutdown(self):
        """Match HA 2026.9: shutdown jobs, background cancellation, then STOP."""
        self.shutdown_stages.append("shutdown_jobs")
        for job in self.shutdown_jobs:
            await job()
        self.shutdown_stages.append("cancel_background_tasks")
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.shutdown_stages.append("homeassistant_stop")
        event = SimpleNamespace(event_type="homeassistant_stop")
        for listener in tuple(self.stop_listeners):
            await listener(event)

    def async_create_background_task(self, target, name):
        task = asyncio.create_task(target, name=name)
        self.tasks.append(task)
        return task

    async def async_add_executor_job(self, method, *args):
        def call():
            self.executor_threads.append(threading.get_ident())
            return method(*args)
        return await asyncio.to_thread(call)

    async def _forbid_service(self, *args, **kwargs):
        raise AssertionError("archive must never operate hardware")

    def change(self, entity, state, attributes=None, *, timestamp=BASE_TIME):
        old = self.state_data.get(entity)
        new = State(state, attributes, timestamp) if state is not None else None
        if new is None:
            self.state_data.pop(entity, None)
        else:
            self.state_data[entity] = new
        event = SimpleNamespace(data={"entity_id": entity, "old_state": old, "new_state": new},
                                time_fired=timestamp)
        for listener in tuple(self.listeners):
            listener(event)
        return new

    def tick(self):
        for method, _interval in tuple(self.timers):
            method(BASE_TIME)


def configs(index=0):
    suffix = str(index)
    common = {"name": "Room " + suffix, "unique_id": "room_" + suffix,
              "temperature_sensor": "sensor.temperature_" + suffix,
              "valve_switch_entity": "switch.valve_" + suffix}
    climate = {**common,
               "target_temperature_entity": "input_number.target_" + suffix,
               "enabled_entity": "input_boolean.enabled_" + suffix,
               "preset_entity": "input_select.preset_" + suffix,
               "predicted_temperature_entity": "sensor.predicted_" + suffix,
               "heat_demand_entity": "binary_sensor.demand_" + suffix,
               "hvac_action_entity": "sensor.action_" + suffix,
               "sensor_valid_entity": "binary_sensor.valid_" + suffix,
               "preset_temperatures": {"home": 22, "away": 18},
               "token": "DO_NOT_ARCHIVE"}
    model = {**common, "boiler_entity": "climate.boiler", "pump_entity": "switch.pump",
             "pump_signal_entity": "binary_sensor.signal",
             "prediction_horizon_entity": "input_number.horizon",
             "residual_cap_entity": "input_number.residual_cap"}
    return climate, model


class ThermalArchiveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hass = FakeHass(self.tmp.name)
        self.archive = telemetry.ThermalArchive(
            self.hass, helper_entities=["input_boolean.floor_heat_closing",
                                       "input_datetime.floor_heat_last_switch_at",
                                       "input_number.floor_heat_start_delay"], min_free_bytes=0)
        self.climate_config, self.model_config = configs()
        self.archive.register_climate("climate.renamed_room", self.climate_config)
        self.archive.register_model("sensor.renamed_model", self.model_config)
        self.hass.state_data.update({
            "climate.renamed_room": State("heat", {"current_temperature": 21.5, "temperature": 22,
                                                    "preset_mode": "home", "hvac_action": "heating",
                                                    "control_ready": True, "private_key": "DO_NOT_ARCHIVE"}),
            "sensor.renamed_model": State("21.7", {"quality": "ready", "input_valid": True,
                                                  "parameters_valid": True, "history_restored": True,
                                                  "heating_confirmed": False, "sample_count": 20,
                                                  "residual_temperature": .1, "history": ["DO_NOT_ARCHIVE"]}),
            "sensor.temperature_0": State("21.5", {"unit_of_measurement": "°C"}),
            "input_number.target_0": State("22"), "input_select.preset_0": State("home"),
            "input_boolean.enabled_0": State("on"), "switch.valve_0": State("on"),
            "climate.boiler": State("heat", {"current_temperature": 38, "temperature": 40,
                                              "hvac_action": "heating", "account_token": "DO_NOT_ARCHIVE"}),
            "switch.pump": State("on"), "binary_sensor.signal": State("on"),
        })

    async def asyncTearDown(self):
        await self.archive.async_stop()
        for task in self.hass.tasks:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.tmp.cleanup()

    async def drain(self):
        await asyncio.wait_for(self.archive._queue.join(), 5)

    def records(self):
        output = []
        for file in sorted((Path(self.tmp.name) / "floor_heat_logs").glob("*.jsonl")):
            output += [json.loads(line) for line in file.read_text().splitlines()]
        return output

    def configure_outdoor_archive(self, entity_id="sensor.outdoor_temperature"):
        self.archive = telemetry.ThermalArchive(
            self.hass, outdoor_temperature_entity=entity_id, min_free_bytes=0)
        self.archive.register_climate("climate.renamed_room", self.climate_config)
        self.archive.register_model("sensor.renamed_model", self.model_config)
        return entity_id

    async def test_start_is_nonblocking_background_and_idempotent(self):
        await self.archive.async_start()
        await self.archive.async_start()
        self.assertEqual(len(self.hass.tasks), 1)
        self.assertEqual(len(self.hass.listeners), 1)
        self.assertEqual(self.hass.timers[0][1], timedelta(seconds=60))
        await self.drain()
        self.assertEqual(self.records()[0]["reason"], "start")
        self.assertTrue(all(thread != self.hass.thread_id for thread in self.hass.executor_threads))

    async def test_minute_full_snapshot_metadata_timezone_and_privacy(self):
        await self.archive.async_start()
        self.hass.tick()
        await self.drain()
        record = self.records()[-1]
        self.assertEqual(record["reason"], "minute")
        self.assertEqual(record["local_date"], "2026-10-22")
        self.assertEqual(record["timezone"], "Asia/Shanghai")
        self.assertEqual(record["timestamp"], BASE_TIME.isoformat())
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["integration_version"], "0.3.3")
        self.assertEqual(record["rooms"]["climate.renamed_room"]["model_entities"], ["sensor.renamed_model"])
        self.assertEqual(record["models"]["sensor.renamed_model"]["parameters"], telemetry._MODEL_DEFAULTS)
        self.assertEqual(record["equipment"]["boilers"]["climate.boiler"]["state"], "heat")
        self.assertEqual(record["helpers"]["input_datetime.floor_heat_last_switch_at"]["state"], "missing")
        self.assertIn("binary_sensor.floor_heat_control_fault", record["control_flags"])
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(record))

    async def test_unconfigured_outdoor_sensor_preserves_existing_archive(self):
        await self.archive.async_start()
        await self.drain()
        self.assertEqual(self.records()[0]["environment"], {})
        self.assertIsNone(self.archive.status()["outdoor_temperature_entity"])
        self.hass.change("sensor.outdoor_temperature", "12", {"unit_of_measurement": "°C"})
        await self.drain()
        self.assertEqual(len(self.records()), 1)

    async def test_outdoor_snapshot_copies_value_unit_and_source_timestamps_only(self):
        entity_id = self.configure_outdoor_archive()
        source = State("-1.25", {"unit_of_measurement": "°C", "latitude": 40,
                                 "longitude": 116, "api_key": "DO_NOT_ARCHIVE"})
        source.last_changed = BASE_TIME - timedelta(hours=1)
        source.last_updated = BASE_TIME - timedelta(minutes=5)
        source.last_reported = BASE_TIME - timedelta(seconds=1)
        self.hass.state_data[entity_id] = source
        await self.archive.async_start()
        await self.drain()
        record = self.records()[0]
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(self.archive.status()["outdoor_temperature_entity"], entity_id)
        self.assertEqual(record["environment"]["outdoor_temperature"], {
            "entity_id": entity_id, "state": "-1.25",
            "attributes": {"unit_of_measurement": "°C"},
            "last_changed": source.last_changed.isoformat(),
            "last_updated": source.last_updated.isoformat(),
            "last_reported": source.last_reported.isoformat(),
        })
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(record))

    async def test_outdoor_value_and_unit_events_affect_all_registered_rooms(self):
        entity_id = self.configure_outdoor_archive()
        other_climate, _ = configs(1)
        self.archive.register_climate("climate.other_room", other_climate)
        self.hass.state_data[entity_id] = State("10", {"unit_of_measurement": "°C"})
        await self.archive.async_start()
        await self.drain()
        # Baseline events do not reread every room; the old/new payload is enough
        # to replay the environment change against either room's minute snapshot.
        with patch.object(self.archive, "_read", side_effect=AssertionError("event reread")):
            self.hass.change(entity_id, "11", {"unit_of_measurement": "°C"})
            self.hass.change(entity_id, "11", {"unit_of_measurement": "°F"})
        await self.drain()
        initial, temperature_event, unit_event = self.records()
        for event in (temperature_event, unit_event):
            self.assertEqual(event["record_type"], "event")
            self.assertEqual(event["baseline_snapshot_sequence"], initial["sequence"])
            self.assertEqual(event["affected_rooms"], ["climate.other_room", "climate.renamed_room"])
            self.assertEqual(event["trigger"]["entity_id"], entity_id)
        self.assertEqual(temperature_event["trigger"]["old"]["state"], "10")
        self.assertEqual(temperature_event["trigger"]["new"]["state"], "11")
        self.assertEqual(unit_event["trigger"]["old"]["attributes"]["unit_of_measurement"], "°C")
        self.assertEqual(unit_event["trigger"]["new"]["attributes"]["unit_of_measurement"], "°F")

    async def test_outdoor_missing_unknown_unavailable_and_recovery_are_explicit(self):
        entity_id = self.configure_outdoor_archive()
        await self.archive.async_start()
        await self.drain()
        initial = self.records()[0]["environment"]["outdoor_temperature"]
        self.assertEqual(initial["state"], "missing")
        self.assertIsNone(initial["last_reported"])
        previous = "missing"
        for value in ("unknown", "unavailable", "12.5", None, "12.6"):
            with self.subTest(value=value):
                self.hass.change(entity_id, value, {"unit_of_measurement": "°C"})
                await self.drain()
                event = self.records()[-1]
                expected = "missing" if value is None else value
                self.assertEqual(event["record_type"], "event")
                self.assertEqual(event["trigger"]["old"]["state"], previous)
                self.assertEqual(event["trigger"]["new"]["state"], expected)
                self.hass.tick()
                await self.drain()
                self.assertEqual(self.records()[-1]["environment"]["outdoor_temperature"]["state"],
                                 expected)
                previous = expected
        self.assertEqual(self.archive.status()["dropped_write"], 0)

    async def test_outdoor_same_value_reports_and_unrelated_attributes_do_not_emit_events(self):
        entity_id = self.configure_outdoor_archive()
        self.hass.state_data[entity_id] = State("12.5", {"unit_of_measurement": "°C"})
        await self.archive.async_start()
        await self.drain()
        self.hass.change(entity_id, "12.5", {"unit_of_measurement": "°C"},
                         timestamp=BASE_TIME + timedelta(seconds=1))
        self.hass.change(entity_id, "12.5", {"unit_of_measurement": "°C",
                                             "friendly_name": "Changed name",
                                             "latitude": 40, "api_key": "DO_NOT_ARCHIVE"},
                         timestamp=BASE_TIME + timedelta(seconds=2))
        await self.drain()
        self.assertEqual(len(self.records()), 1)
        self.hass.tick()
        await self.drain()
        snapshot = self.records()[-1]["environment"]["outdoor_temperature"]
        self.assertEqual(snapshot["last_reported"], (BASE_TIME + timedelta(seconds=2)).isoformat())
        self.assertEqual(snapshot["attributes"], {"unit_of_measurement": "°C"})
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(self.records()))

    async def test_outdoor_overlap_preserves_model_diagnostics_and_numeric_event_filter(self):
        entity_id = self.configure_outdoor_archive("sensor.renamed_model")
        source = self.hass.state_data[entity_id]
        source.attributes["unit_of_measurement"] = "°C"
        await self.archive.async_start()
        await self.drain()
        initial = self.records()[0]
        model = initial["models"][entity_id]["state"]
        self.assertEqual(model["attributes"]["quality"], "ready")
        self.assertTrue(model["attributes"]["input_valid"])
        self.assertEqual(model["attributes"]["residual_temperature"], .1)
        environment = initial["environment"]["outdoor_temperature"]
        self.assertEqual(environment["state"], "21.7")
        self.assertEqual(environment["attributes"], {"unit_of_measurement": "°C"})
        self.assertEqual(environment["last_updated"], BASE_TIME.isoformat())
        self.hass.change(entity_id, "21.8", {**source.attributes, "sample_count": 21,
                                             "residual_temperature": .099})
        await self.drain()
        self.assertEqual(len(self.records()), 1)
        self.hass.tick()
        await self.drain()
        snapshot = self.records()[-1]
        self.assertEqual(snapshot["models"][entity_id]["state"]["attributes"]["residual_temperature"], .099)
        self.assertEqual(snapshot["environment"]["outdoor_temperature"]["state"], "21.8")
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(self.records()))

    async def test_outdoor_overlap_preserves_projection_numeric_event_filter(self):
        entity_id = self.configure_outdoor_archive(self.climate_config["predicted_temperature_entity"])
        attrs = {"unit_of_measurement": "°C", "private_data": "DO_NOT_ARCHIVE"}
        self.hass.state_data[entity_id] = State("21.7", attrs)
        await self.archive.async_start()
        await self.drain()
        self.hass.change(entity_id, "21.8", attrs)
        await self.drain()
        self.assertEqual(len(self.records()), 1)
        self.hass.tick()
        await self.drain()
        snapshot = self.records()[-1]
        environment = snapshot["environment"]["outdoor_temperature"]
        self.assertEqual(environment["state"], "21.8")
        self.assertEqual(environment["attributes"], {"unit_of_measurement": "°C"})
        self.assertEqual(environment["last_reported"], BASE_TIME.isoformat())
        self.assertEqual(snapshot["rooms"]["climate.renamed_room"]["inputs"]["predicted_temperature_entity"]["state"],
                         "21.8")
        self.assertNotIn("DO_NOT_ARCHIVE", json.dumps(self.records()))

    async def test_event_is_immediate_and_distinguishes_trigger_snapshot_time(self):
        await self.archive.async_start()
        event_time = BASE_TIME - timedelta(seconds=2)
        self.hass.change("switch.valve_0", "off", timestamp=event_time)
        await self.drain()
        record = self.records()[-1]
        self.assertEqual(record["reason"], "state_changed")
        self.assertEqual(record["trigger"]["timestamp"], event_time.isoformat())
        self.assertEqual(record["timestamp"], BASE_TIME.isoformat())
        self.assertEqual(record["trigger"]["old"]["state"], "on")
        self.assertEqual(record["trigger"]["new"]["state"], "off")
        self.assertEqual(record["rooms"]["climate.renamed_room"]["inputs"]["valve_switch_entity"]["state"], "off")

    async def test_successful_snapshot_allows_small_event_without_state_rereads(self):
        await self.archive.async_start()
        await self.drain()
        with patch.object(self.archive, "_read", side_effect=AssertionError("event reread room state")):
            self.hass.change("switch.valve_0", "off")
        await self.drain()
        initial, event = self.records()
        self.assertEqual(initial["record_type"], "snapshot")
        self.assertEqual(event["record_type"], "event")
        self.assertEqual(event["baseline_snapshot_sequence"], initial["sequence"])
        self.assertEqual(event["affected_rooms"], ["climate.renamed_room"])
        self.assertEqual(event["trigger"]["old"]["state"], "on")
        self.assertEqual(event["trigger"]["new"]["state"], "off")
        self.assertEqual(event["archive_status"]["written"], 1)
        for key in ("rooms", "models", "helpers", "equipment", "control_flags"):
            self.assertNotIn(key, event)

    async def test_midnight_first_event_is_full_until_snapshot_succeeds(self):
        await self.archive.async_start()
        await self.drain()
        next_day = BASE_TIME + timedelta(days=1)
        with patch.object(telemetry.dt_util, "utcnow", return_value=next_day):
            self.hass.change("switch.valve_0", "off", timestamp=next_day)
            await self.drain()
            self.hass.change("switch.valve_0", "on", timestamp=next_day)
            await self.drain()
        records = self.records()
        rollover, event = records[-2:]
        self.assertEqual(rollover["local_date"], "2026-10-23")
        self.assertEqual(rollover["record_type"], "snapshot")
        self.assertEqual(rollover["reason"], "state_changed")
        self.assertEqual(rollover["trigger"]["new"]["state"], "off")
        self.assertIn("rooms", rollover)
        self.assertEqual(event["record_type"], "event")
        self.assertEqual(event["baseline_snapshot_sequence"], rollover["sequence"])

    async def test_failed_first_snapshot_does_not_allow_event_without_baseline(self):
        real_append = telemetry.ArchiveWriter.append
        calls = 0
        def append(writer, *args):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("first record failed")
            return real_append(writer, *args)
        with patch.object(telemetry.ArchiveWriter, "append", append):
            await self.archive.async_start()
            await self.drain()
            self.assertEqual(self.archive._snapshot_dates, {})
            self.hass.change("switch.valve_0", "off")
            await self.drain()
            self.hass.change("switch.valve_0", "on")
            await self.drain()
        snapshot, event = self.records()
        self.assertEqual(snapshot["record_type"], "snapshot")
        self.assertEqual(snapshot["reason"], "state_changed")
        self.assertIn("rooms", snapshot)
        self.assertEqual(event["record_type"], "event")
        self.assertEqual(event["baseline_snapshot_sequence"], snapshot["sequence"])

    async def test_dropped_snapshot_does_not_mark_baseline_successful(self):
        with patch.object(telemetry.ArchiveWriter, "append", return_value={
                "written": False, "dropped": True, "reason": "low_disk"}):
            await self.archive.async_start()
            await self.drain()
        self.assertEqual(self.archive._snapshot_dates, {})
        self.hass.change("switch.valve_0", "off")
        await self.drain()
        self.assertEqual(self.records()[0]["record_type"], "snapshot")

    async def test_each_minute_is_full_and_advances_event_baseline(self):
        await self.archive.async_start()
        await self.drain()
        self.hass.tick()
        await self.drain()
        self.hass.change("switch.valve_0", "off")
        await self.drain()
        _, minute, event = self.records()
        self.assertEqual(minute["record_type"], "snapshot")
        self.assertIn("rooms", minute)
        self.assertEqual(event["baseline_snapshot_sequence"], minute["sequence"])

    async def test_hot_registration_rejects_inflight_old_configuration_baseline(self):
        await self.archive.async_start()
        # The initial snapshot has been copied but its disk job has not run yet.
        climate, model = configs(1)
        self.archive.register_climate("climate.added_late", climate)
        self.archive.register_model("sensor.added_late", model)
        await self.drain()
        self.assertEqual(self.archive._snapshot_dates, {})
        self.hass.change("switch.valve_0", "off")
        await self.drain()
        self.hass.change("switch.valve_0", "on")
        await self.drain()
        old, updated, event = self.records()
        self.assertNotEqual(old["registry_revision"], updated["registry_revision"])
        self.assertEqual(updated["record_type"], "snapshot")
        self.assertIn("climate.added_late", updated["rooms"])
        self.assertEqual(event["record_type"], "event")
        self.assertEqual(event["baseline_snapshot_sequence"], updated["sequence"])

    async def test_event_room_relationships_use_actual_configuration(self):
        climate, model = configs(1)
        self.archive.register_climate("climate.second_renamed", climate)
        self.archive.register_model("sensor.other_model", model)
        # Room target helpers are also present in the global helper inventory.
        self.archive._helpers.add("input_number.target_1")
        self.archive._rebuild_roles()
        await self.archive.async_start()
        await self.drain()
        self.hass.change("switch.valve_1", "on")
        self.hass.change("switch.pump", "off")
        self.hass.change("input_number.floor_heat_start_delay", "180")
        self.hass.change("input_number.target_1", "23")
        await self.drain()
        events = self.records()[1:]
        self.assertEqual(events[0]["affected_rooms"], ["climate.second_renamed"])
        self.assertEqual(events[1]["affected_rooms"], ["climate.renamed_room", "climate.second_renamed"])
        self.assertEqual(events[2]["affected_rooms"], events[1]["affected_rooms"])
        self.assertEqual(events[3]["affected_rooms"], ["climate.second_renamed"])

    async def test_deployed_eight_room_daily_size_budget(self):
        # Use the actual deployment fixture's entity lengths and helper inventory.
        # PyYAML is already a required dependency of this repository's test suite.
        import yaml
        root = Path(__file__).resolve().parents[1]
        package = yaml.safe_load((root / "examples/packages/floor_heat_curve.yaml").read_text())
        climates = yaml.safe_load((root / "examples/climate.yaml").read_text())
        models = [config for config in package["sensor"] if config["platform"] == "floor_heat_proxy"]
        helpers = [f"{domain}.{name}" for domain in ("input_boolean", "input_number", "input_datetime", "input_select")
                   for name in package.get(domain, {}) if name.startswith("floor_heat_")]
        self.assertEqual(len(climates), 8)
        self.assertEqual(len(models), 8)
        for room in ("zhu_wo", "er_tong_fang", "lao_ren_fang", "shu_fang",
                     "can_ting", "qi_ju_shi", "da_ting", "wan_ju_fang"):
            self.assertIn(f"input_boolean.floor_heat_{room}_predictive_control", helpers)
        self.assertEqual(len(helpers), 56)
        outdoor_entity = package["floor_heat_proxy"]["telemetry"]["outdoor_temperature_entity"]
        archive = telemetry.ThermalArchive(self.hass, helper_entities=helpers, min_free_bytes=0,
                                           outdoor_temperature_entity=outdoor_entity)
        self.hass.state_data[outdoor_entity] = State("-10.123456789", {"unit_of_measurement": "°C"})
        for index, config in enumerate(climates):
            climate_id = f"climate.actual_room_with_custom_name_{index}"
            archive.register_climate(climate_id, config)
            for key in telemetry._CLIMATE_INPUTS:
                self.hass.state_data[config[key]] = State("22.123456789", {"unit_of_measurement": "°C"})
            self.hass.state_data[climate_id] = State("heat", {
                key: 22.123456789 for key in telemetry._CLIMATE_ATTRIBUTES})
        for index, config in enumerate(models):
            model_id = f"sensor.actual_model_with_custom_name_{index}"
            archive.register_model(model_id, config)
            for key in telemetry._MODEL_INPUTS:
                self.hass.state_data.setdefault(config[key], State("22.123456789"))
            self.hass.state_data[model_id] = State("22.123456789", {
                key: 22.123456789 for key in telemetry._MODEL_ATTRIBUTES})
        for entity in helpers:
            self.hass.state_data[entity] = State("2026-10-22 00:01:00")
        snapshot, _date = archive._snapshot("minute", None)
        archive._snapshot_dates[snapshot["local_date"]] = snapshot["sequence"]
        largest_event = 0
        for entity_id, role in archive._roles.items():
            state = self.hass.state_data.get(entity_id)
            trigger = {"entity_id": entity_id, "timestamp": BASE_TIME.isoformat(),
                       "old": archive._state_copy(entity_id, state, role),
                       "new": archive._state_copy(entity_id, state, role)}
            event, _date = archive._snapshot("state_changed", trigger)
            size = len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()) + 1
            largest_event = max(largest_event, size)
        full_bytes = len(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        # Include an outdoor change every minute in addition to the existing
        # equipment/helper event allowance, without raising the on-disk cap.
        budget = 1442 * full_bytes + (2304 + 1440) * largest_event
        self.assertEqual(archive.status()["max_daily_bytes"], 128 * 1024 * 1024)
        self.assertLess(budget, archive.status()["max_daily_bytes"],
                        f"daily estimate {budget / 1024**2:.2f} MiB; full={full_bytes}, event={largest_event}")

    async def test_immutable_snapshot_does_not_read_states_from_executor(self):
        await self.archive.async_start()
        self.hass.change("sensor.temperature_0", "22.5")
        self.hass.state_data["sensor.temperature_0"].state = "99"
        self.hass.state_data["climate.renamed_room"].attributes["temperature"] = 99
        await self.drain()
        record = self.records()[-1]
        self.assertEqual(record["rooms"]["climate.renamed_room"]["inputs"]["temperature_sensor"]["state"], "22.5")
        self.assertEqual(record["rooms"]["climate.renamed_room"]["climate"]["attributes"]["temperature"], 22)

    async def test_repeated_state_and_unrelated_entity_are_filtered(self):
        await self.archive.async_start()
        self.hass.change("switch.valve_0", "on", {"last_seen": "new"})
        self.hass.change("light.unrelated", "on")
        self.hass.change("sensor.temperature_0", "21.5", {"unit_of_measurement": "°C"}, timestamp=BASE_TIME + timedelta(seconds=1))
        await self.drain()
        self.assertEqual(len(self.records()), 1)

    async def test_model_numeric_noise_filtered_but_validity_events_retained(self):
        await self.archive.async_start()
        original = dict(self.hass.state_data["sensor.renamed_model"].attributes)
        self.hass.change("sensor.renamed_model", "21.8", {**original, "sample_count": 21,
                                                          "residual_temperature": .099})
        self.hass.change("sensor.renamed_model", "21.8", {**original, "quality": "warming_up"})
        self.hass.change("sensor.renamed_model", "unavailable", {**original, "quality": "warming_up"})
        await self.drain()
        self.assertEqual(len(self.records()), 3)
        self.assertEqual(self.records()[-1]["trigger"]["new"]["state"], "unavailable")

    async def test_model_boolean_event_fields_are_each_observed(self):
        await self.archive.async_start()
        attributes = dict(self.hass.state_data["sensor.renamed_model"].attributes)
        for key in ("input_valid", "parameters_valid", "heating_confirmed", "history_restored"):
            attributes[key] = not attributes[key]
            self.hass.change("sensor.renamed_model", "21.7", attributes)
        await self.drain()
        self.assertEqual(len(self.records()), 5)

    async def test_shadow_actions_and_reasons_are_archived_without_numerical_event_noise(self):
        await self.archive.async_start()
        await self.drain()
        entity_id = "sensor.renamed_model"
        attributes = dict(self.hass.state_data[entity_id].attributes)
        def update(action, reason, trough):
            forecast = {"action": action, "reason": reason, "trough_open_now": trough}
            self.hass.change(entity_id, "21.7", {**attributes, "comfort_forecast": forecast})
        update("wait", "near_target", 21.8)
        update("wait", "near_target", 21.79)
        update("open", "cooling", 21.67)
        update("open", "persistent_deficit", 21.67)
        await self.drain()
        forecasts = [record["trigger"]["new"]["attributes"]["comfort_forecast"] for record in self.records()[1:]]
        self.assertEqual([(x["action"], x["reason"]) for x in forecasts],
                         [("wait", "near_target"), ("open", "cooling"), ("open", "persistent_deficit")])
        self.hass.tick()
        await self.drain()
        snapshot = self.records()[-1]
        self.assertEqual(snapshot["models"][entity_id]["state"]["attributes"]["comfort_forecast"], forecasts[-1])

    async def test_climate_numeric_prediction_noise_filtered_controls_retained(self):
        await self.archive.async_start()
        attrs = dict(self.hass.state_data["climate.renamed_room"].attributes)
        self.hass.change("climate.renamed_room", "heat", {**attrs, "predicted_temperature": 21.8})
        self.hass.change("climate.renamed_room", "heat", {**attrs, "temperature": 23})
        await self.drain()
        self.assertEqual(len(self.records()), 2)

    async def test_boiler_mode_temperature_and_action_events(self):
        await self.archive.async_start()
        attrs = {"current_temperature": 38, "temperature": 40, "hvac_action": "heating"}
        self.hass.change("climate.boiler", "heat", {**attrs, "current_temperature": 39})
        self.hass.change("climate.boiler", "heat", {**attrs, "hvac_action": "idle"})
        self.hass.change("climate.boiler", "off", attrs)
        await self.drain()
        self.assertEqual(len(self.records()), 4)

    async def test_all_device_helper_and_control_flags_events(self):
        await self.archive.async_start()
        entities = ("switch.pump", "binary_sensor.signal", "input_number.target_0",
                    "input_select.preset_0", "input_boolean.enabled_0", "input_number.horizon",
                    "input_number.residual_cap", "input_boolean.floor_heat_closing",
                    "input_datetime.floor_heat_last_switch_at", "input_number.floor_heat_start_delay",
                    *telemetry._GLOBAL_FLAGS)
        for entity in entities:
            self.hass.change(entity, "test_changed")
        await self.drain()
        self.assertEqual(len(self.records()), 1 + len(entities))

    async def test_custom_projection_parameter_helpers_include_actual_values(self):
        self.hass.state_data["input_number.horizon"] = State("25")
        self.hass.state_data["input_number.residual_cap"] = State("0.25")
        await self.archive.async_start()
        await self.drain()
        helpers = self.records()[0]["helpers"]
        self.assertEqual(helpers["input_number.horizon"]["state"], "25")
        self.assertEqual(helpers["input_number.residual_cap"]["state"], "0.25")

    async def test_missing_unknown_unavailable_and_nan_are_explicit_json(self):
        self.hass.state_data["sensor.temperature_0"] = State("unavailable")
        self.hass.state_data["switch.valve_0"] = State("unknown")
        self.hass.state_data["sensor.renamed_model"].attributes["trend_slope"] = float("nan")
        await self.archive.async_start()
        await self.drain()
        record = self.records()[0]
        inputs = record["rooms"]["climate.renamed_room"]["inputs"]
        self.assertEqual(inputs["temperature_sensor"]["state"], "unavailable")
        self.assertEqual(inputs["valve_switch_entity"]["state"], "unknown")
        self.assertEqual(inputs["sensor_valid_entity"]["state"], "missing")
        self.assertIsNone(record["models"]["sensor.renamed_model"]["state"]["attributes"]["trend_slope"])
        json.dumps(record, allow_nan=False)

    async def test_eight_rooms_join_by_hardware_not_slug(self):
        for index in range(1, 8):
            climate, model = configs(index)
            self.archive.register_climate(f"climate.user_renamed_{index}", climate)
            self.archive.register_model(f"sensor.custom_{8-index}", model)
        await self.archive.async_start()
        await self.drain()
        record = self.records()[0]
        self.assertEqual(len(record["rooms"]), 8)
        self.assertEqual(len(record["models"]), 8)
        self.assertEqual(len(record["equipment"]["boilers"]), 1)
        for index in range(1, 8):
            room = record["rooms"][f"climate.user_renamed_{index}"]
            self.assertEqual(room["model_entities"], [f"sensor.custom_{8-index}"])
            self.assertEqual(len(room["inputs"]), 9)

    async def test_registration_removal_and_stale_unsubscribe(self):
        old = self.archive.register_climate("climate.same", self.climate_config)
        current = self.archive.register_climate("climate.same", self.climate_config)
        old()
        self.assertEqual(self.archive.status()["climate_count"], 2)
        current()
        current()
        self.assertEqual(self.archive.status()["climate_count"], 1)
        remove = self.archive.register_model("sensor.extra", self.model_config)
        remove()
        self.assertNotIn("sensor.extra", self.archive._roles)

    async def test_bounded_queue_drops_without_blocking_events(self):
        # No event-loop yield: the disk worker cannot yet drain this burst.
        await self.archive.async_start()
        for index in range(300):
            self.hass.change("switch.valve_0", str(index))
        self.assertEqual(self.archive.status()["queue_size"], 255)
        self.assertEqual(self.archive.status()["dropped_queue"], 46)
        await self.drain()
        self.hass.tick()
        await self.drain()
        self.assertEqual(self.records()[-1]["archive_status"]["dropped_queue"], 46)

    async def test_full_producer_queue_preserves_start_and_stop_records(self):
        await self.archive.async_start()
        for index in range(300):
            self.hass.change("switch.valve_0", str(index))
        await self.archive.async_stop()
        records = self.records()
        self.assertEqual(records[0]["reason"], "start")
        self.assertEqual(records[-1]["reason"], "stop")
        self.assertEqual(len(records), 256)

    async def test_write_error_recovers_and_warns_only_once_per_failure_run(self):
        writer = telemetry.ArchiveWriter
        calls = 0
        def constructor(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise OSError("disk temporarily unavailable")
            return writer(*args, **kwargs)
        with patch.object(telemetry, "ArchiveWriter", constructor), patch.object(telemetry._LOGGER, "warning") as warning:
            await self.archive.async_start()
            self.hass.tick()
            await self.drain()
            self.assertEqual(self.archive.status()["dropped_write"], 2)
            self.assertEqual(warning.call_count, 1)
            self.hass.tick()
            await self.drain()
            self.assertIsNone(self.archive.status()["last_error"])
            self.assertIsNotNone(self.archive.status()["last_success"])
            self.assertEqual(self.records()[0]["archive_status"]["dropped_write"], 2)

    async def test_writer_drop_limits_are_visible_without_affecting_entities(self):
        self.archive._writer_options["max_daily_bytes"] = 1
        before = dict(self.hass.state_data)
        await self.archive.async_start()
        await self.drain()
        self.assertEqual(self.archive.status()["dropped_write"], 1)
        self.assertEqual(self.archive.status()["last_error"], "daily_limit")
        self.assertEqual(self.hass.state_data, before)

    async def test_stop_drains_records_flushes_and_unregisters_idempotently(self):
        await self.archive.async_start()
        self.hass.change("switch.valve_0", "off")
        await self.archive.async_stop()
        await self.archive.async_stop()
        self.assertEqual([r["reason"] for r in self.records()], ["start", "state_changed", "stop"])
        self.assertFalse(self.hass.listeners)
        self.assertFalse(self.hass.timers)
        self.assertFalse(self.archive.status()["worker_running"])
        self.assertIsNone(self.archive._writer)
        self.assertEqual(self.archive.status()["queue_size"], 0)
        self.hass.change("switch.valve_0", "on")
        self.assertEqual(len(self.records()), 3)

    async def test_ha_shutdown_job_drains_before_background_cancel_and_stop_fallback(self):
        # HA 2026.9 bounds Stage 1 at 20 seconds; our drain must leave headroom.
        self.assertEqual(telemetry._STOP_TIMEOUT, 15)
        self.assertLess(telemetry._STOP_TIMEOUT, 20)
        real_writer = telemetry.ArchiveWriter
        writers = []
        class CountingWriter(real_writer):
            def __init__(writer, *args, **kwargs):
                super().__init__(*args, **kwargs)
                writer.close_calls = 0
                writers.append(writer)

            def close(writer):
                writer.close_calls += 1
                return super().close()

        async def stop_archive(_event=None):
            await self.archive.async_stop()

        self.hass.async_add_shutdown_job(stop_archive)
        self.hass.bus.async_listen("homeassistant_stop", stop_archive)
        with patch.object(telemetry, "ArchiveWriter", CountingWriter):
            await self.archive.async_start()
            self.hass.tick()
            for index in range(6):
                self.hass.change("switch.valve_0", str(index))
            # All records are still queued when HA enters its first shutdown stage.
            self.assertEqual(self.archive.status()["queue_size"], 8)
            await self.hass.async_shutdown()
        records = self.records()
        self.assertEqual(self.hass.shutdown_stages,
                         ["shutdown_jobs", "cancel_background_tasks", "homeassistant_stop"])
        self.assertEqual([record["sequence"] for record in records], list(range(1, 10)))
        self.assertEqual(sum(record["reason"] == "stop" for record in records), 1)
        self.assertEqual(records[-1]["reason"], "stop")
        self.assertEqual(records[-1]["record_type"], "snapshot")
        self.assertEqual(writers[0].close_calls, 1)
        self.assertEqual(len(writers), 1)
        self.assertEqual(self.archive.status()["written"], 9)
        self.assertEqual(self.archive.status()["dropped_queue"], 0)
        self.assertEqual(self.archive.status()["dropped_write"], 0)
        self.assertFalse(self.archive._worker.cancelled())
        self.assertTrue(self.archive._worker.done())
        self.assertEqual(self.archive.status()["queue_size"], 0)
        self.assertIsNone(self.archive._writer)

    async def test_ha_shutdown_waits_for_inflight_write_before_cancel_stage(self):
        real_writer = telemetry.ArchiveWriter
        entered = threading.Event()
        release = threading.Event()
        writers = []
        class DelayedWriter(real_writer):
            def __init__(writer, *args, **kwargs):
                super().__init__(*args, **kwargs)
                writer.close_calls = 0
                writers.append(writer)

            def append(writer, *args):
                if not entered.is_set():
                    entered.set()
                    release.wait(3)
                return super().append(*args)

            def close(writer):
                writer.close_calls += 1
                return super().close()

        async def stop_archive(_event=None):
            await self.archive.async_stop()

        self.hass.async_add_shutdown_job(stop_archive)
        self.hass.bus.async_listen("homeassistant_stop", stop_archive)
        with patch.object(telemetry, "ArchiveWriter", DelayedWriter):
            await self.archive.async_start()
            await asyncio.to_thread(entered.wait, 2)
            self.hass.change("switch.valve_0", "off")
            shutdown = asyncio.create_task(self.hass.async_shutdown())
            try:
                await asyncio.sleep(.01)
                self.assertFalse(shutdown.done())
                self.assertEqual(self.hass.shutdown_stages, ["shutdown_jobs"])
                self.assertFalse(self.archive._worker.cancelled())
                self.assertEqual(writers[0].close_calls, 0)
            finally:
                release.set()
                await asyncio.wait_for(shutdown, 3)
        self.assertEqual([record["reason"] for record in self.records()],
                         ["start", "state_changed", "stop"])
        self.assertEqual(writers[0].close_calls, 1)
        self.assertEqual(self.archive.status()["dropped_queue"], 0)
        self.assertEqual(self.archive.status()["dropped_write"], 0)
        self.assertFalse(self.archive._worker.cancelled())
        self.assertIsNone(self.archive._writer)

    async def test_restart_appends_new_start_without_replacing_old_records(self):
        await self.archive.async_start()
        await self.archive.async_stop()
        await self.archive.async_start()
        await self.archive.async_stop()
        records = self.records()
        self.assertEqual([r["reason"] for r in records], ["start", "stop", "start", "stop"])
        self.assertEqual([r["sequence"] for r in records], [1, 2, 3, 4])

    async def test_stop_timeout_returns_without_unsafe_concurrent_close(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.archive._sync_append
        def blocked(*args):
            entered.set()
            release.wait(3)
            return original(*args)
        with patch.object(self.archive, "_sync_append", blocked), patch.object(telemetry, "_STOP_TIMEOUT", .02):
            await self.archive.async_start()
            await asyncio.to_thread(entered.wait, 2)
            await self.archive.async_stop()
            self.assertEqual(self.archive.status()["last_error"], "shutdown_timeout")
            self.assertTrue(self.archive.status()["worker_running"])
            release.set()
            await asyncio.wait_for(self.archive._worker, 3)
        self.assertIsNone(self.archive._writer)

    async def test_worker_cancellation_with_inflight_write_serializes_close(self):
        entered = threading.Event()
        release = threading.Event()
        real_writer = telemetry.ArchiveWriter
        class BlockingWriter(real_writer):
            def append(writer, *args):
                entered.set()
                release.wait(3)
                return super().append(*args)
        with patch.object(telemetry, "ArchiveWriter", BlockingWriter):
            await self.archive.async_start()
            await asyncio.to_thread(entered.wait, 2)
            self.archive._worker.cancel()
            await asyncio.sleep(.01)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(self.archive._worker, 3)
        self.assertFalse(self.archive._active)
        self.assertFalse(self.hass.listeners)
        self.assertFalse(self.hass.timers)
        self.assertIsNone(self.archive._writer)

    async def test_failed_stop_snapshot_still_wakes_and_closes_idle_worker(self):
        await self.archive.async_start()
        await self.drain()
        with patch.object(self.archive, "_snapshot", side_effect=ValueError("bad snapshot")):
            await asyncio.wait_for(self.archive.async_stop(), .5)
        self.assertFalse(self.archive.status()["worker_running"])
        self.assertIsNone(self.archive._writer)
        self.assertIn("bad snapshot", self.archive.status()["last_error"])

    async def test_stopped_instance_ignores_late_timer(self):
        await self.archive.async_start()
        await self.archive.async_stop()
        self.archive._handle_timer(BASE_TIME)
        self.assertEqual(len(self.records()), 2)


if __name__ == "__main__":
    unittest.main()
