"""Bounded, local diagnostics for floor heating; this module never controls devices.

State reads and snapshot copies happen in the HA event loop. The single queue
worker passes only detached JSON values to executor jobs. Disk failures must not
change the heating system's availability or interrupt its control callbacks.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import math
import threading
from uuid import uuid4
from zoneinfo import ZoneInfo

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .telemetry_archive import ArchiveWriter

_LOGGER = logging.getLogger(__name__)
_QUEUE_LIMIT = 256
# HA's first shutdown stage has its own 20-second bound. Leave time for the
# executor close and stage transitions instead of racing that outer timeout.
_STOP_TIMEOUT = 15
_GLOBAL_FLAGS = (
    "binary_sensor.floor_heat_any_demand",
    "binary_sensor.floor_heat_any_valve_on",
    "binary_sensor.floor_heat_boiler_permitted",
    "binary_sensor.floor_heat_control_fault",
)
_CLIMATE_INPUTS = (
    "temperature_sensor", "target_temperature_entity", "enabled_entity",
    "preset_entity", "predicted_temperature_entity", "heat_demand_entity",
    "hvac_action_entity", "valve_switch_entity", "sensor_valid_entity",
)
_MODEL_INPUTS = (
    "target_temperature_entity", "enabled_entity", "automation_enabled_entity",
    "temperature_sensor", "valve_switch_entity", "boiler_entity", "pump_entity",
    "pump_signal_entity", "prediction_horizon_entity", "residual_cap_entity", "outdoor_temperature_entity",
)
_MODEL_DEFAULTS = {
    "charge_minutes": 30, "decay_minutes": 60, "smoothing_minutes": 3, "comfort_half_band": 0.3,
    "max_correction": 1, "max_source_age_seconds": 18000, "cooling_hold_minutes": 0, "response_lag_minutes": 0, "warm_stop_advance": 0,
}
_MODEL_ATTRIBUTES = (
    "phase_forecast", "comfort_forecast",
    "coasting_after_close",
    "input_valid", "quality", "slope_10m", "slope_30m", "trend_slope",
    "residual_temperature", "trend_delta", "predicted_temperature",
    "sample_count", "coverage_minutes", "heating_confirmed",
    "source_age_seconds", "parameters_valid", "history_restored", "sustained_cooling_temperature",
)
_MODEL_EVENT_ATTRIBUTES = (
    "coasting_after_close",
    "input_valid", "quality", "parameters_valid", "heating_confirmed",
    "history_restored", "sustained_cooling_temperature",
)
_CLIMATE_EVENT_ATTRIBUTES = (
    "current_temperature", "temperature", "preset_mode", "hvac_action",
    "control_ready", "prediction_available", "heat_demand", "sensor_valid",
    "valve_state", "valve_available",
)
_CLIMATE_ATTRIBUTES = _CLIMATE_EVENT_ATTRIBUTES + ("predicted_temperature",)
_BOILER_ATTRIBUTES = ("current_temperature", "temperature", "hvac_action")
_UNAVAILABLE = {"missing", "unknown", "unavailable"}


def _json_value(value):
    """Copy only JSON scalar/container values, converting nonfinite numbers to null."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()
                if isinstance(key, (str, int))}
    return None


def _iso(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _copy_config(config, inputs, *, model=False):
    """Allowlist configuration; never copy credentials or unrelated attributes."""
    result = {key: config[key] for key in inputs if isinstance(config.get(key), str)}
    for key in ("name", "unique_id"):
        if isinstance(config.get(key), str):
            result[key] = config[key]
    if model:
        result.update({key: _json_value(config.get(key, default))
                       for key, default in _MODEL_DEFAULTS.items()})
    else:
        presets = config.get("preset_temperatures", {})
        if isinstance(presets, dict):
            result["preset_temperatures"] = {
                key: _json_value(value) for key, value in presets.items()
                if key in {"none", "home", "comfort", "sleep", "away"}
            }
    return result


class ThermalArchive:
    """Observe registered entities without calling a Home Assistant service."""

    def __init__(self, hass, *, retention_days=30, sample_interval_seconds=60,
                 max_daily_bytes=128 * 1024 * 1024, min_free_bytes=512 * 1024 * 1024,
                 helper_entities=None, outdoor_temperature_entity=None,
                 integration_version="0.3.3"):
        self.hass = hass
        self._path = str(hass.config.path("floor_heat_logs"))
        self._writer_options = dict(retention_days=retention_days,
                                    max_daily_bytes=max_daily_bytes,
                                    min_free_bytes=min_free_bytes)
        self._interval = sample_interval_seconds
        self._version = integration_version
        self._helpers = set(helper_entities or [])
        self._outdoor_temperature_entity = outdoor_temperature_entity
        self._climates = {}
        self._models = {}
        self._roles = {}
        self._queue = asyncio.Queue(maxsize=_QUEUE_LIMIT)
        self._worker = None
        self._close_job = None
        self._active = False
        self._stopping = False
        self._abandon = False
        self._unsubscribers = []
        self._lifecycle = asyncio.Lock()
        self._writer = None
        # Executor cancellation cannot stop an already running disk operation.
        # The lock and closed flag ensure a late append and final close never
        # concurrently use the writer or reopen it after shutdown.
        self._io_lock = threading.Lock()
        self._writer_closed = False
        self._boot_id = str(uuid4())
        self._sequence = 0
        # An enqueued or failed snapshot cannot be an event's replay baseline.
        # Keep only dates successfully written by this worker in this process.
        self._snapshot_dates = {}
        self._registry_revision = 0
        self._error_signature = None
        self._stats = dict(written=0, written_bytes=0, dropped_queue=0,
                           dropped_write=0, last_error=None, last_success=None,
                           last_file=None, shutdown_timeouts=0)
        self._rebuild_roles()

    @callback
    def register_climate(self, entity_id, config):
        return self._register(self._climates, entity_id,
                              _copy_config(config, _CLIMATE_INPUTS))

    @callback
    def register_model(self, entity_id, config):
        return self._register(self._models, entity_id,
                              _copy_config(config, _MODEL_INPUTS, model=True))

    def _register(self, collection, entity_id, config):
        collection[entity_id] = config
        self._registry_revision += 1
        self._snapshot_dates.clear()
        self._rebuild_roles()

        @callback
        def remove():
            # An old entity's removal must not remove its newer replacement.
            if collection.get(entity_id) is config:
                collection.pop(entity_id, None)
                self._registry_revision += 1
                self._snapshot_dates.clear()
                self._rebuild_roles()
        return remove

    def _rebuild_roles(self):
        roles = {entity: "value" for entity in (*_GLOBAL_FLAGS, *self._helpers)}
        for config in self._climates.values():
            for key in _CLIMATE_INPUTS:
                if key in config:
                    roles[config[key]] = "projection" if key == "predicted_temperature_entity" else "value"
        for config in self._models.values():
            for key in _MODEL_INPUTS:
                if key in config:
                    if key == "outdoor_temperature_entity":
                        roles.setdefault(config[key], "outdoor_temperature")
                    else:
                        roles[config[key]] = "boiler" if key == "boiler_entity" else "value"
        roles.update({entity: "climate" for entity in self._climates})
        roles.update({entity: "model" for entity in self._models})
        if self._outdoor_temperature_entity is not None:
            # A misconfigured environmental source must not change diagnostic
            # attributes or event filtering for an existing model/projection.
            roles.setdefault(self._outdoor_temperature_entity, "outdoor_temperature")
        self._roles = roles

    @callback
    def status(self):
        return {**self._stats, "active": self._active,
                "worker_running": self._worker is not None and not self._worker.done(),
                "queue_size": self._queue.qsize(), "queue_limit": self._queue.maxsize,
                "path": self._path, "retention_days": self._writer_options["retention_days"],
                "max_daily_bytes": self._writer_options["max_daily_bytes"],
                "min_free_bytes": self._writer_options["min_free_bytes"],
                "sample_interval_seconds": self._interval,
                "outdoor_temperature_entity": self._outdoor_temperature_entity,
                "climate_count": len(self._climates), "model_count": len(self._models),
                "boot_id": self._boot_id, "sequence": self._sequence}

    async def async_start(self):
        """Start once; the background worker never participates in HA startup drain."""
        async with self._lifecycle:
            if (self._active or (self._worker is not None and not self._worker.done())
                    or (self._close_job is not None and not self._close_job.done())):
                return
            self._queue = asyncio.Queue(maxsize=_QUEUE_LIMIT)
            self._stopping = self._abandon = self._writer_closed = False
            self._active = True
            self._enqueue("start")
            self._unsubscribers = [
                self.hass.bus.async_listen("state_changed", self._handle_event),
                async_track_time_interval(self.hass, self._handle_timer,
                                          timedelta(seconds=self._interval)),
            ]
            self._worker = self.hass.async_create_background_task(
                self._worker_loop(), "floor_heat_proxy thermal archive")

    async def async_stop(self):
        """Stop producers, record shutdown, and wait at most 15 seconds for drain."""
        async with self._lifecycle:
            if not self._active:
                return
            self._active = False
            while self._unsubscribers:
                self._unsubscribers.pop()()
            self._stopping = True
            # Reserve a shutdown record even after a burst has filled the queue.
            if self._queue.full():
                self._queue.get_nowait()
                self._queue.task_done()
                self._stats["dropped_queue"] += 1
            if not self._enqueue("stop"):
                # Even a malformed snapshot must wake an idle worker to close.
                self._queue.put_nowait((None, None))
            try:
                await asyncio.wait_for(asyncio.shield(self._worker), _STOP_TIMEOUT)
            except TimeoutError:
                self._abandon = True
                self._drop_pending()
                self._stats["shutdown_timeouts"] += 1
                self._report_error("shutdown_timeout")
                # Do not cancel a running executor write. The worker closes the
                # writer after that operation finishes; HA shutdown can continue.

    @callback
    def _handle_timer(self, _now):
        if self._active:
            self._enqueue("minute")

    @callback
    def _handle_event(self, event):
        if not self._active:
            return
        try:
            entity_id = event.data.get("entity_id")
            role = self._roles.get(entity_id)
            if role is None:
                return
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            if self._signature(old, role) == self._signature(new, role):
                return
            self._enqueue("state_changed", {
                "entity_id": entity_id, "timestamp": _iso(event.time_fired),
                "old": self._state_copy(entity_id, old, role),
                "new": self._state_copy(entity_id, new, role),
            })
        except Exception as err:  # Logging is never allowed to break device callbacks.
            self._stats["dropped_write"] += 1
            self._report_error(f"snapshot: {type(err).__name__}: {err}")

    @staticmethod
    def _attributes(role, *, event=False):
        if role == "model":
            return _MODEL_EVENT_ATTRIBUTES if event else _MODEL_ATTRIBUTES
        if role == "climate":
            return _CLIMATE_EVENT_ATTRIBUTES if event else _CLIMATE_ATTRIBUTES
        if role == "boiler":
            return _BOILER_ATTRIBUTES
        return ("unit_of_measurement",)

    def _signature(self, state, role):
        value = state.state if state is not None else "missing"
        if role in {"model", "projection"}:
            value = value if value in _UNAVAILABLE else "available"
        attrs = getattr(state, "attributes", {}) if state is not None else {}
        keys = self._attributes(role, event=True)
        signature = value, tuple((key, _json_value(attrs.get(key))) for key in keys)
        if role == "model" and isinstance(forecast := attrs.get("comfort_forecast"), dict):
            # Archive recommendation transitions at event time. Numerical drift
            # within the same recommendation is covered by the minute snapshots.
            return (*signature, forecast.get("action"), forecast.get("reason"))
        return signature

    def _state_copy(self, entity_id, state, role=None):
        if state is None:
            return {"entity_id": entity_id, "state": "missing", "attributes": {},
                    "last_changed": None, "last_updated": None, "last_reported": None}
        attrs = getattr(state, "attributes", {})
        return {"entity_id": entity_id, "state": _json_value(state.state),
                "attributes": {key: _json_value(attrs[key])
                               for key in self._attributes(role or self._roles.get(entity_id))
                               if key in attrs},
                **{key: _iso(getattr(state, key, None))
                   for key in ("last_changed", "last_updated", "last_reported")}}

    def _read(self, entity_id):
        return self._state_copy(entity_id, self.hass.states.get(entity_id))

    def _snapshot(self, reason, trigger):
        now = dt_util.utcnow()
        timezone_name = self.hass.config.time_zone
        local_date = now.astimezone(ZoneInfo(timezone_name)).date()
        self._sequence += 1
        header = {"schema_version": 1, "integration_version": self._version,
                  "boot_id": self._boot_id, "sequence": self._sequence,
                  "timestamp": _iso(now), "timezone": timezone_name,
                  "local_date": local_date.isoformat(), "reason": reason,
                  "registry_revision": self._registry_revision,
                  "trigger": trigger, "archive_status": self.status()}
        baseline = self._snapshot_dates.get(local_date.isoformat())
        if reason == "state_changed" and baseline is not None:
            # Events already carry detached old/new values and source timestamps.
            # Avoid reading every room again for a single changed entity. Each
            # local day's first successful record remains a full replay baseline.
            return {**header, "record_type": "event",
                    "baseline_snapshot_sequence": baseline,
                    "affected_rooms": self._affected_rooms(trigger["entity_id"])}, local_date
        models = {
            entity: {"state": self._read(entity),
                     "entities": {key: config[key] for key in _MODEL_INPUTS if key in config},
                     "parameters": {key: config[key] for key in _MODEL_DEFAULTS},
                     "name": config.get("name"), "unique_id": config.get("unique_id")}
            for entity, config in self._models.items()
        }
        rooms = {}
        for entity, config in self._climates.items():
            join_key = (config.get("temperature_sensor"), config.get("valve_switch_entity"))
            rooms[entity] = {
                "name": config.get("name"), "unique_id": config.get("unique_id"),
                "climate": self._read(entity),
                "inputs": {key: self._read(config[key]) for key in _CLIMATE_INPUTS if key in config},
                "model_entities": [model_id for model_id, model_config in self._models.items()
                                   if (model_config.get("temperature_sensor"),
                                       model_config.get("valve_switch_entity")) == join_key],
                "preset_temperatures": _json_value(config.get("preset_temperatures", {})),
            }
        equipment = {}
        for label, key in (("boilers", "boiler_entity"), ("pumps", "pump_entity"),
                           ("pump_signals", "pump_signal_entity")):
            ids = sorted({config[key] for config in self._models.values() if key in config})
            equipment[label] = {entity: self._read(entity) for entity in ids}
        # Projection parameters may use custom helper names outside floor_heat_.
        # Record their actual values even when the global helper list omits them.
        helper_ids = self._helpers | {
            config[key] for config in self._models.values()
            for key in ("prediction_horizon_entity", "residual_cap_entity")
            if key in config
        }
        environment = {}
        if self._outdoor_temperature_entity is not None:
            environment["outdoor_temperature"] = self._state_copy(
                self._outdoor_temperature_entity,
                self.hass.states.get(self._outdoor_temperature_entity),
                role="outdoor_temperature",
            )
        return {**header, "record_type": "snapshot", "rooms": rooms, "models": models,
                "equipment": equipment,
                "environment": environment,
                "helpers": {entity: self._read(entity) for entity in sorted(helper_ids)},
                "control_flags": {entity: self._read(entity) for entity in _GLOBAL_FLAGS}}, local_date

    def _affected_rooms(self, entity_id):
        """Relate a change to configured rooms without deriving IDs from names.

        Shared controls and the explicitly configured global helper set can affect
        every room. Direct room/model inputs are joined by temperature and valve.
        """
        if entity_id == self._outdoor_temperature_entity:
            return sorted(self._climates)
        model_rooms = {
            (config.get("temperature_sensor"), config.get("valve_switch_entity"))
            for model_id, config in self._models.items()
            if entity_id == model_id or any(config.get(key) == entity_id for key in _MODEL_INPUTS)
        }
        affected = sorted(
            climate_id for climate_id, config in self._climates.items()
            if entity_id == climate_id
            or any(config.get(key) == entity_id for key in _CLIMATE_INPUTS)
            or (config.get("temperature_sensor"), config.get("valve_switch_entity")) in model_rooms
        )
        if affected:
            return affected
        if entity_id in self._helpers or entity_id in _GLOBAL_FLAGS:
            return sorted(self._climates)
        return []

    def _enqueue(self, reason, trigger=None):
        # Preserve the first start record and reserve the last slot for stop.
        if self._queue.full() or (reason != "stop" and self._queue.qsize() >= self._queue.maxsize - 1):
            self._stats["dropped_queue"] += 1
            return False
        try:
            record = self._snapshot(reason, trigger)
            self._queue.put_nowait(record)
            return True
        except Exception as err:
            self._stats["dropped_write"] += 1
            self._report_error(f"snapshot: {type(err).__name__}: {err}")
            return False

    def _sync_append(self, record, local_date):
        with self._io_lock:
            if self._writer_closed:
                return {"written": False, "dropped": True, "reason": "stopped"}
            if self._writer is None:
                self._writer = ArchiveWriter(self._path, **self._writer_options)
            result = self._writer.append(record, local_date)
            if record["reason"] in {"start", "minute", "stop"}:
                self._writer.flush()
            return result

    def _sync_close(self):
        with self._io_lock:
            self._writer_closed = True
            if self._writer is not None:
                try:
                    self._writer.close()
                finally:
                    self._writer = None

    async def _worker_loop(self):
        try:
            while not self._abandon:
                if self._stopping and self._queue.empty():
                    break
                record, local_date = await self._queue.get()
                try:
                    if record is None:
                        continue
                    result = await self.hass.async_add_executor_job(
                        self._sync_append, record, local_date)
                    if result["written"]:
                        if (record["record_type"] == "snapshot"
                                and record["registry_revision"] == self._registry_revision):
                            self._snapshot_dates[record["local_date"]] = record["sequence"]
                            # Bound runtime bookkeeping even on long-lived HA hosts.
                            cutoff = local_date - timedelta(days=self._writer_options["retention_days"])
                            self._snapshot_dates = {
                                day: sequence for day, sequence in self._snapshot_dates.items()
                                if day >= cutoff.isoformat()
                            }
                        self._stats["written"] += 1
                        self._stats["written_bytes"] += result.get("bytes", 0)
                        self._stats["last_success"] = _iso(dt_util.utcnow())
                        self._stats["last_file"] = result.get("file")
                        self._stats["last_error"] = None
                        self._error_signature = None
                    else:
                        self._stats["dropped_write"] += 1
                        self._report_error(result.get("reason") or "write_dropped")
                except Exception as err:
                    self._stats["dropped_write"] += 1
                    self._report_error(f"write: {type(err).__name__}: {err}")
                finally:
                    self._queue.task_done()
        finally:
            self._active = False
            while self._unsubscribers:
                self._unsubscribers.pop()()
            self._drop_pending()
            # Close is serialized with any disk job that survived task cancellation.
            # Shield its future so HA cancelling the worker cannot cancel the close.
            try:
                self._close_job = asyncio.ensure_future(
                    self.hass.async_add_executor_job(self._sync_close))
                await asyncio.shield(self._close_job)
            except Exception as err:
                self._report_error(f"close: {type(err).__name__}: {err}")

    def _drop_pending(self):
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
            self._stats["dropped_queue"] += 1

    def _report_error(self, message):
        self._stats["last_error"] = message
        if self._error_signature is None:
            _LOGGER.warning("Floor heating archive: %s", message)
        self._error_signature = message
