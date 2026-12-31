"""Persistent, read-only thermal prediction sensor for each heating room."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
import logging
import math
from typing import Any

import voluptuous as vol

from homeassistant.components.sensor import (
    PLATFORM_SCHEMA,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    CONF_NAME,
    CONF_UNIQUE_ID,
    EVENT_HOMEASSISTANT_STOP,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import dt as dt_util

from .thermal_model import ThermalModel
from .phase_forecast import RoomPhaseForecast
from .comfort_forecast import ComfortForecast
from .weather_cooling import WeatherCooling
from .lag_backfill import async_apply_lag_backfill
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_DEPENDENCIES = (
    "temperature_sensor",
    "valve_switch_entity",
    "boiler_entity",
    "pump_entity",
    "pump_signal_entity",
    "prediction_horizon_entity",
    "residual_cap_entity",
)
_MODEL_ATTRIBUTES = (
    "input_valid",
    "quality",
    "slope_10m",
    "slope_30m",
    "trend_slope",
    "residual_temperature",
    "trend_delta",
    "predicted_temperature",
    "sample_count",
    "coverage_minutes",
    "heating_confirmed",
    "sustained_cooling_temperature",
)
_SAVE_DELAY_SECONDS = 30
_STARTUP_SOURCE_WAIT_SECONDS = 300
_COAST_SECONDS = 60 * 60
_OUTDOOR_MAX_AGE_SECONDS = 3 * 3600


def _finite_number(value: Any) -> float | None:
    """Reject unavailable, malformed and non-finite numeric inputs."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _positive_config(value: Any) -> float:
    number = _finite_number(value)
    if number is None or number <= 0:
        raise vol.Invalid("must be a finite positive number")
    return number


def _nonnegative_config(value: Any) -> float:
    number = _finite_number(value)
    if number is None or number < 0:
        raise vol.Invalid("must be a finite nonnegative number")
    return number


def _outdoor_reading(state, now: float) -> tuple[float | None, str]:
    """Accept measured Celsius/Fahrenheit weather with a recent source update."""
    if state is None:
        return None, "missing"
    temperature = _finite_number(state.state)
    if temperature is None:
        return None, "unavailable"
    updated = getattr(state, "last_updated", None)
    if not isinstance(updated, datetime) or updated.tzinfo is None:
        return None, "invalid_time"
    age = now - updated.timestamp()
    if age < 0:
        return None, "invalid_time"
    if age > _OUTDOOR_MAX_AGE_SECONDS:
        return None, "stale"
    unit = getattr(state, "attributes", {}).get("unit_of_measurement")
    if unit in ("°F", "℉"):
        temperature = (temperature - 32) * 5 / 9
    elif unit not in ("°C", "℃"):
        return None, "invalid_unit"
    if not -80 <= temperature <= 65:
        return None, "out_of_range"
    return temperature, "valid"


PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_NAME): cv.string,
        # The ID also forms a Store filename; do not accept path separators.
        vol.Required(CONF_UNIQUE_ID): vol.All(
            cv.string, vol.Match(r"^[A-Za-z0-9_-]+$")
        ),
        **{vol.Required(key): cv.entity_id for key in _DEPENDENCIES},
        vol.Optional("target_temperature_entity"): cv.entity_id,
        vol.Optional("enabled_entity"): cv.entity_id,
        vol.Optional("automation_enabled_entity"): cv.entity_id,
        vol.Optional("outdoor_temperature_entity"): vol.All(cv.entity_id, vol.Match(r"^sensor\.")),
        vol.Optional("comfort_half_band", default=0.3): _positive_config,
        vol.Optional("comfort_max_report_age_seconds", default=14400): _positive_config,
        vol.Optional("residual_cap"): vol.All(_nonnegative_config, vol.Range(max=1.5)),
        vol.Optional("warm_stop_advance", default=0): vol.All(_nonnegative_config, vol.Range(max=0.35)),
        vol.Optional("response_lag_minutes", default=0): vol.All(_nonnegative_config, vol.Range(max=240)),
        vol.Optional("charge_minutes", default=30): _positive_config,
        vol.Optional("decay_minutes", default=60): _positive_config,
        vol.Optional("smoothing_minutes", default=3): _positive_config,
        vol.Optional("max_correction", default=1): _nonnegative_config,
        vol.Optional("max_source_age_seconds", default=18000): _positive_config,
        vol.Optional("cooling_hold_minutes", default=0): vol.All(_nonnegative_config, vol.Range(max=90)),
    }
)


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up one thermal model from a YAML sensor platform entry."""
    async_add_entities([FloorHeatThermalSensor(hass, config)])


class FloorHeatThermalSensor(SensorEntity):
    """Observe temperatures and confirmed heat delivery without operating hardware."""

    _attr_should_poll = False
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer-lines"
    _attr_suggested_display_precision = 2

    def __init__(self, hass: HomeAssistant, config: ConfigType) -> None:
        self.hass = hass
        self._archive_config = dict(config)
        self._attr_name = config[CONF_NAME]
        self._attr_unique_id = config[CONF_UNIQUE_ID]
        self._entities = {key: config[key] for key in _DEPENDENCIES}
        for key in ("target_temperature_entity", "enabled_entity", "automation_enabled_entity"):
            if key in config:
                self._entities[key] = config[key]
        self._phase_model = (
            RoomPhaseForecast(config["response_lag_minutes"], config.get("cooling_hold_minutes", 0),
                              config.get("charge_minutes", 30), config.get("decay_minutes", 60),
                              config.get("warm_stop_advance", 0))
            if config.get("response_lag_minutes", 0) > 0 else None
        )
        self._heated_this_opening = False
        self._last_heated_close = None
        self._max_source_age = config.get("max_source_age_seconds", 18000)
        self._model = ThermalModel(
            charge_minutes=config.get("charge_minutes", 30),
            decay_minutes=config.get("decay_minutes", 60),
            trend_smoothing_minutes=config.get("smoothing_minutes", 3),
            max_correction=config.get("max_correction", 1),
        )
        self._store = Store(
            hass,
            1,
            f"floor_heat_proxy.{self._attr_unique_id}",
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=True,
        )
        # Sample weather on the existing timer and control callbacks. Weather
        # updates must not add observations to the active control model.
        self._outdoor_entity = config.get("outdoor_temperature_entity")
        self._half_band = config.get("comfort_half_band", 0.3)
        self._comfort_max_report_age = config.get("comfort_max_report_age_seconds", 14400)
        self._fixed_residual_cap = config.get("residual_cap")
        self._weather = self._comfort = self._weather_store = None
        self._weather_target = None
        self._weather_save_pending = False
        self._comfort_failed = False
        if self._phase_model is not None and self._outdoor_entity:
            self._weather = WeatherCooling()
            self._comfort = ComfortForecast()
            self._weather_store = Store(
                hass, 1, f"{DOMAIN}.weather_cooling.{self._attr_unique_id}", private=True,
                atomic_writes=True, serialize_in_event_loop=True,
            )
        self._attr_native_value: float | None = None
        self._attr_available = False
        self._result: dict[str, Any] = {}
        self._source_age: float | None = None
        # Only distinct, accepted source readings count. A restart starts a new run.
        self._cooling_readings: deque[tuple[float, float]] = deque(maxlen=512)
        self._cooling_hold_seconds = config.get("cooling_hold_minutes", 0) * 60
        self._parameters_valid = False
        self._projection_parameters = {
            "horizon_minutes": 25.0,
            "residual_cap": self._fixed_residual_cap if self._fixed_residual_cap is not None else 0.25,
        }
        self._restored = False
        self._active = False
        self._unsubscribers = []
        self._stop_unsubscribe = None
        self._save_pending = False
        self._startup_wait_deadline: float | None = None
        self._waiting_for_source = False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Publish bounded diagnostics, keeping historical samples in private storage."""
        return {
            **{key: self._result.get(key) for key in _MODEL_ATTRIBUTES},
            **({"phase_forecast": self._result.get("phase_forecast")} if self._phase_model else {}),
            **({"comfort_forecast": self._result.get("comfort_forecast")} if self._comfort else {}),
            "source_age_seconds": self._source_age,
            "parameters_valid": self._parameters_valid,
            "coasting_after_close": self._result.get("coasting_after_close", False),
            "history_restored": self._restored,
            "temperature_sensor_entity": self._entities["temperature_sensor"],
            "valve_switch_entity": self._entities["valve_switch_entity"],
        }

    async def async_added_to_hass(self) -> None:
        """Restore history before observing the current state and registering updates."""
        if self._active:
            return
        await super().async_added_to_hass()
        self._active = True
        try:
            stored = await self._store.async_load()
            data = stored
            if data is not None:
                if isinstance(data, dict):
                    data = dict(data)
                    lag_history = data.pop("response_lag", None)
                    if self._phase_model and lag_history is not None:
                        self._phase_model.lag.restore_state(lag_history, dt_util.utcnow().timestamp())
                    close = data.pop("last_heated_close", None)
                    if (isinstance(close, list) and len(close) == 3
                            and all(_finite_number(v) is not None for v in close)):
                        self._last_heated_close = tuple(float(v) for v in close)
                self._restored = self._model.restore_state(
                    data, dt_util.utcnow().timestamp()
                )
                if self._restored:
                    # A helper may still be restoring. Preserve the validated
                    # stored cap instead of clipping retained heat to a default.
                    self._projection_parameters["residual_cap"] = data["cap"]
                    if self._phase_model:
                        await async_apply_lag_backfill(
                            self.hass, self._attr_unique_id, self._store, stored,
                            self._phase_model.lag, dt_util.utcnow().timestamp(),
                        )
                else:
                    self._last_heated_close = None
                    _LOGGER.warning(
                        "%s: ignored invalid or future thermal history", self._attr_unique_id
                    )
        except (HomeAssistantError, OSError, ValueError, TypeError) as err:
            _LOGGER.warning("%s: could not restore thermal history: %s", self._attr_unique_id, err)

        if self._weather_store is not None:
            try:
                saved = await self._weather_store.async_load()
                if isinstance(saved, dict) and saved.get("source") == self._outdoor_entity:
                    self._weather.restore_state(saved.get("history"), dt_util.utcnow().timestamp())
            except (HomeAssistantError, OSError, ValueError, TypeError) as err:
                _LOGGER.warning("%s: could not restore weather observations: %s", self._attr_unique_id, err)

        if self._restored and not self.hass.is_running:
            self._startup_wait_deadline = (
                dt_util.utcnow().timestamp() + _STARTUP_SOURCE_WAIT_SECONDS
            )
        self._unsubscribers = [
            async_track_state_change_event(
                self.hass, list(self._entities.values()), self._handle_state_change
            ),
            async_track_time_interval(
                self.hass, self._handle_timer, timedelta(seconds=60)
            ),
        ]
        self._stop_unsubscribe = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._handle_stop
        )
        self.async_on_remove(self._cancel_listeners)
        archive = getattr(self.hass, "data", {}).get(DOMAIN, {}).get("archive")
        if archive is not None:
            try:
                self.async_on_remove(archive.register_model(self.entity_id, self._archive_config))
            except Exception:
                _LOGGER.exception("Could not register model with observation archive")
        self._update(dt_util.utcnow())

    async def async_will_remove_from_hass(self) -> None:
        """Stop subscriptions and flush the latest model state on entity removal."""
        self._cancel_listeners()
        await self._async_save()
        await super().async_will_remove_from_hass()

    def _cancel_listeners(self) -> None:
        self._active = False
        while self._unsubscribers:
            self._unsubscribers.pop()()
        if self._stop_unsubscribe is not None:
            self._stop_unsubscribe()
            self._stop_unsubscribe = None

    async def _handle_stop(self, _event) -> None:
        # async_listen_once removes itself before dispatch; cancelling it again
        # makes the HA event bus log an unknown-listener exception.
        self._stop_unsubscribe = None
        self._cancel_listeners()
        await self._async_save()

    async def _handle_state_change(self, event) -> None:
        if self._active:
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            valve_changed = event.data.get("entity_id") == self._entities["valve_switch_entity"]
            if (valve_changed and new is not None and new.state == STATE_ON
                    and (old is None or old.state != STATE_ON)):
                self._heated_this_opening = False
            closed = (valve_changed and old is not None and old.state == STATE_ON
                      and new is not None and new.state == "off")
            self._update(dt_util.utcnow(), valve_closed=closed)

    async def _handle_timer(self, now: datetime) -> None:
        if self._active:
            self._update(now)

    def _state(self, key: str):
        return self.hass.states.get(self._entities[key])

    def _number(self, key: str) -> float | None:
        state = self._state(key)
        return _finite_number(state.state) if state is not None else None

    def _is_state(self, key: str, expected: str) -> bool:
        state = self._state(key)
        return state is not None and state.state == expected

    def _sustained_cooling_temperature(self, source, temperature, now):
        """Return the latest value if consecutive source changes show a recent drop."""
        readings = self._cooling_readings
        if temperature is None:
            readings.clear()
            return None
        changed = source.last_changed.timestamp()
        if changed > now:
            readings.clear()
            return None
        # The timer, a helper change, or an equivalent numeric state (e.g. 21.30)
        # must never renew a drop. Use the originating state change as its clock.
        if not readings or temperature != readings[-1][1]:
            if readings and (changed <= readings[-1][0] or temperature > readings[-1][1]):
                readings.clear()
            while readings and changed - readings[0][0] > 4 * 3600:
                readings.popleft()
            readings.append((changed, temperature))
        if (len(readings) >= 3 and self._cooling_hold_seconds <= now - readings[-1][0] <= 90 * 60
                and readings[0][1] - temperature >= 0.2 - 1e-9):
            return temperature
        return None

    def _update(self, now: datetime, *, valve_closed: bool = False) -> None:
        """Take a timed sample; its timestamp never refreshes source freshness."""
        timestamp = now.timestamp()
        source = self._state("temperature_sensor")
        self._source_age = None
        if source is not None:
            updated = source.last_updated
            if isinstance(updated, datetime) and updated.tzinfo is not None:
                self._source_age = timestamp - updated.timestamp()
        source_fresh = (
            self._source_age is not None
            and math.isfinite(self._source_age)
            and 0 <= self._source_age <= self._max_source_age
        )
        horizon = self._number("prediction_horizon_entity")
        residual_cap = (
            self._fixed_residual_cap
            if self._fixed_residual_cap is not None
            else self._number("residual_cap_entity")
        )
        self._parameters_valid = (
            horizon is not None and horizon >= 0
            and residual_cap is not None and residual_cap >= 0
        )
        heating = (
            self._is_state("valve_switch_entity", STATE_ON)
            and self._is_state("boiler_entity", "heat")
            and self._is_state("pump_entity", STATE_ON)
            and self._is_state("pump_signal_entity", STATE_ON)
        )
        # Invalid helpers must not produce a substitute prediction or confirm
        # heating. Keep valid real temperature observations and the last valid
        # parameters so helpers restoring at startup do not erase the history.
        if self._parameters_valid:
            self._projection_parameters = {
                "horizon_minutes": horizon, "residual_cap": residual_cap
            }
        source_pending = source is None or source.state in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        self._waiting_for_source = (
            self._startup_wait_deadline is not None
            and timestamp < self._startup_wait_deadline
            and source_pending
        )
        if self._waiting_for_source:
            # No sample is fabricated while the integration providing room
            # temperature starts. restore_state advances cooling and retains
            # original sample/accepted timestamps, including across restarts.
            self._waiting_for_source = self._advance_waiting_history(timestamp)
        if self._waiting_for_source:
            snapshot = self._model.export_state()
            samples = snapshot["samples"]
            self._result = {
                "input_valid": False,
                "quality": "waiting_for_source",
                "predicted_temperature": None,
                "heating_confirmed": False,
                "residual_temperature": snapshot["residual"],
                "sample_count": len(samples),
                "coverage_minutes": (samples[-1][0] - samples[0][0]) / 60 if samples else 0,
            }
        else:
            # Grace applies only to the first missing source at HA startup.
            # A real reading (even invalid), expiry or a clock discontinuity
            # ends it permanently; later outages invalidate immediately.
            self._startup_wait_deadline = None
            self._result = self._model.update(
                timestamp,
                self._number("temperature_sensor"),
                heating and self._parameters_valid,
                source_valid=source_fresh,
                **self._projection_parameters,
            )
        if not self._parameters_valid and not self._waiting_for_source:
            self._result = {
                **self._result,
                "input_valid": False,
                "quality": "invalid_parameters",
                "predicted_temperature": None,
            }
        predicted = _finite_number(self._result.get("predicted_temperature"))
        self._attr_available = bool(self._result.get("input_valid")) and predicted is not None
        self._attr_native_value = predicted if self._attr_available else None
        self._result["coasting_after_close"] = self._coasting_after_close(timestamp, valve_closed)
        temperature = self._number("temperature_sensor") if self._attr_available else None
        if self._phase_model:
            valve = self._state("valve_switch_entity")
            valve_on = valve.state == STATE_ON if valve is not None and valve.state in ("off", STATE_ON) else None
            enabled = all(self._is_state(key, STATE_ON) for key in ("enabled_entity", "automation_enabled_entity")
                          if key in self._entities)
            phase = self._phase_model.update(
                timestamp, temperature=temperature,
                changed=source.last_changed.timestamp() if temperature is not None else None,
                valve_on=valve_on, heating=self._result.get("heating_confirmed") is True,
                target=self._number("target_temperature_entity") if "target_temperature_entity" in self._entities else None,
                valid=self._attr_available, enabled=enabled, coasting=self._result["coasting_after_close"],
                horizon_minutes=horizon, residual_cap=residual_cap,
            )
            self._result["phase_forecast"] = phase
            self._result["sustained_cooling_temperature"] = temperature if phase["source"] == "cooling_fit" else None
            self._result["predicted_temperature"] = phase["temperature"]
            self._attr_native_value = phase["temperature"]
            self._attr_available = phase["temperature"] is not None
            if self._comfort is not None:
                try:
                    self._update_comfort(timestamp, source, valve_on, enabled, phase, residual_cap)
                    self._comfort_failed = False
                except Exception:
                    # A fault in the observer must never block the active heat-demand path.
                    if not self._comfort_failed:
                        _LOGGER.exception("%s: comfort observer failed", self._attr_unique_id)
                    self._comfort_failed = True
                    self._result["comfort_forecast"] = {"action": "unavailable", "reason": "observer_error"}
        else:
            self._result["sustained_cooling_temperature"] = self._sustained_cooling_temperature(
                source, temperature, timestamp
            )
        self.async_write_ha_state()
        if not self._save_pending:
            # Bound the delay even if source updates arrive more often than 30s.
            self._save_pending = True
            self._store.async_delay_save(self._data_to_save, _SAVE_DELAY_SECONDS)

    def _update_comfort(self, now, source, valve_on, enabled, phase, residual_cap):
        """Publish a counterfactual recommendation, independent of heat demand."""
        temperature, target = phase["observed"], phase["target"]
        valid = self._attr_available and self._parameters_valid
        # last_reported alone can advance when the integration republishes its
        # cached state. Neither the model timer nor another entity's update is
        # a new room measurement.
        reported = source.last_updated.timestamp() if valid else None
        changed = source.last_changed.timestamp() if valid else None
        outdoor, outdoor_status = _outdoor_reading(self.hass.states.get(self._outdoor_entity), now)
        coasting = self._result["coasting_after_close"]
        observation = {"temperature": temperature, "changed": reported, "outdoor": outdoor}
        dirty = False
        if self._weather_target is not None and target != self._weather_target:
            # A change of operating target interrupts only the unfinished window.
            dirty = self._weather.update(now, **observation, eligible=False)
        self._weather_target = target
        eligible = valid and enabled and valve_on is False and not coasting
        dirty = self._weather.update(now, **observation, eligible=eligible) or dirty
        if dirty and not self._weather_save_pending:
            self._weather_save_pending = True
            self._weather_store.async_delay_save(self._weather_to_save, _SAVE_DELAY_SECONDS)
        weather = self._weather.estimate(temperature, outdoor)
        warming = self._phase_model.warming
        recommendation = self._comfort.update(
            now, temperature=temperature, changed=changed, reported=reported, target=target,
            valve_on=valve_on, enabled=enabled, valid=valid, coasting=coasting,
            phase={**phase, "heating_confirmed": self._result["heating_confirmed"],
                   "delivered_heat_c": warming.delivered_heat_c,
                   "confirmed_rise_c_per_hour": warming.confirmed_rise_c_per_hour,
                   "charge_minutes": warming.charge_minutes},
            residual_cap=residual_cap, weather=weather, half_band=self._half_band,
            max_report_age=min(self._max_source_age, self._comfort_max_report_age),
        )
        self._result["comfort_forecast"] = {
            **recommendation, "outdoor_c": outdoor, "outdoor_status": outdoor_status,
            "weather": weather,
        }

    def _weather_to_save(self):
        self._weather_save_pending = False
        return {"source": self._outdoor_entity, "history": self._weather.export_state()}

    def _coasting_after_close(self, now: float, valve_closed: bool) -> bool:
        """Wait for observed heat to emerge after a confirmed heated valve cycle."""
        if "target_temperature_entity" not in self._entities:
            return False
        if self._is_state("valve_switch_entity", STATE_ON):
            self._last_heated_close = None
            self._heated_this_opening |= self._result.get("heating_confirmed") is True
            return False
        current = self._number("temperature_sensor") if self._attr_available else None
        target = self._number("target_temperature_entity")
        if valve_closed:
            self._last_heated_close = (
                (now, current, target)
                if self._heated_this_opening and current is not None and target is not None
                else None
            )
            self._heated_this_opening = False
        if self._last_heated_close is None:
            return False
        closed_at, closed_temperature, closed_target = self._last_heated_close
        if (not 0 <= now - closed_at < _COAST_SECONDS
                or (target is not None and target != closed_target)
                or (current is not None and
                    (current < closed_temperature or current < closed_target - 0.5))):
            self._last_heated_close = None
            return False
        return (self._is_state("valve_switch_entity", "off")
                and current is not None and target is not None)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        if self._waiting_for_source:
            self._advance_waiting_history(dt_util.utcnow().timestamp())
        data = self._model.export_state()
        if self._phase_model:
            data["response_lag"] = self._phase_model.lag.export_state()
        if self._last_heated_close is not None:
            data["last_heated_close"] = list(self._last_heated_close)
        return data

    def _advance_waiting_history(self, timestamp: float) -> bool:
        """Advance only cooling; never change the original measurement times."""
        return self._model.restore_state(self._model.export_state(), timestamp)

    async def _async_save(self) -> None:
        try:
            await self._store.async_save(self._data_to_save())
            self._save_pending = False
        except (HomeAssistantError, OSError, ValueError, TypeError) as err:
            _LOGGER.error("%s: could not save thermal history: %s", self._attr_unique_id, err)
        if self._weather_save_pending:
            try:
                await self._weather_store.async_save(self._weather_to_save())
            except (HomeAssistantError, OSError, ValueError, TypeError) as err:
                _LOGGER.error("%s: could not save weather observations: %s", self._attr_unique_id, err)
