"""Forecast a room using observations from its current valve phase."""

from __future__ import annotations

from collections import deque
from math import fsum

from .response_lag import RoomResponseLag
from .warm_response import WarmResponse


def preheat_forecast(readings, now, lag_minutes):
    """Project the off-valve cooling slope to the expected temperature trough.

    The caller supplies successive lower, distinct temperatures in time order.
    Include a held endpoint for elapsed time since the last change, so a plateau
    weakens the fitted rate without counting as another independent fall.
    """
    if len(readings) < 3 or lag_minutes <= 0:
        return None
    begin, high = readings[0]
    last, low = readings[-1]
    if (not 20 * 60 <= last - begin <= 4 * 3600 or not 0 <= now - last <= 90 * 60
            or high - low < 0.2 - 1e-9):
        return None
    points = [((t - begin) / 3600, value) for t, value in readings]
    if now > last:
        points.append(((now - begin) / 3600, low))
    mean_time = fsum(t for t, _ in points) / len(points)
    mean_value = fsum(value for _, value in points) / len(points)
    rate = (fsum((t - mean_time) * (value - mean_value) for t, value in points)
            / fsum((t - mean_time) ** 2 for t, _ in points))
    if rate >= 0:
        return None
    return {"observed": low, "temperature": low + max(-0.5, rate * lag_minutes / 60),
            "rate_c_per_hour": rate}


class RoomPhaseForecast:
    """Keep closed-valve cooling and open-valve warming observations separate."""

    def __init__(self, seed_minutes, cooling_hold_minutes, charge_minutes=30, decay_minutes=60,
                 warm_stop_advance=0.0):
        self.lag = RoomResponseLag(seed_minutes)
        self.warming = WarmResponse(charge_minutes=charge_minutes, decay_minutes=decay_minutes)
        self._hold_minutes = cooling_hold_minutes
        self._warm_stop_advance = warm_stop_advance
        self._closed_readings = deque(maxlen=512)
        self._phase = None
        self._last_update = None
        self._opening_target = None
        self._target = self._previous_target = None
        self._target_changed_at = None
        self._preheat_until = None
        self._opening_low = None
        self._last_opening_drop = None

    def update(self, now, *, temperature, changed, valve_on, heating, target, valid,
               enabled, coasting, horizon_minutes, residual_cap=0.25):
        if target != self._target:
            self._target_changed_at = now
            self._previous_target, self._target = self._target, target
        self.lag.observe(now, temperature=temperature, reported_at=changed, valve=valve_on,
                         heating=heating, target=target, valid=valid and enabled)
        lag = self.lag.minutes(now)
        valid = bool(valid and temperature is not None and target is not None
                     and changed is not None and changed <= now and valve_on is not None)
        phase = ("on" if valve_on else "off") if valid else None
        if self._last_update is not None and not 0 <= now - self._last_update <= 5 * 60:
            self._phase = None
            self._opening_target = None
        self._last_update = now
        edge = self._phase != phase
        self.warming.update(now, temperature=temperature, source_changed=changed,
                            valve_on=valve_on, heating_confirmed=heating, valid=valid,
                            opened=edge, horizon_minutes=horizon_minutes, residual_cap=residual_cap)
        if edge:
            last_closed = self._closed_readings[-1][1] if self._closed_readings else None
            self._closed_readings.clear()
            self._preheat_until = None
            if (self._phase == "off" and phase == "on" and enabled
                    and self._opening_target is not None and target >= self._opening_target
                    and last_closed is not None
                    and temperature <= last_closed):
                # Capture only an admitted closed-valve request. Its old fit is
                # discarded; the open valve now uses its own observed response.
                self._preheat_until = now + (lag + 15) * 60
                self._opening_low = temperature
                self._last_opening_drop = now
            self._opening_target = target if self._preheat_until is not None else None
        self._phase = phase
        result = {"phase": phase, "observed": temperature, "target": target,
                  "source": "observed" if valid else "unavailable",
                  "temperature": temperature if valid else None,
                  "rate_c_per_hour": None, "lag_minutes": lag,
                  "lag_samples": self.lag.count(now), "preheat": False, "holding": False,
                  "rising": False, "advance_stop": False,
                  "target_changed_at": self._target_changed_at, "previous_target": self._previous_target,
                  "ready_above": False, "ready_below": False}
        if phase == "off":
            points = self._closed_readings
            if not points:
                # A temperature carried across the transition anchors this new
                # phase at the transition time, never backdated into heating.
                points.append((now, temperature))
            elif temperature != points[-1][1]:
                if changed <= points[-1][0]:
                    # A late/out-of-order source value cannot establish a drop
                    # before this phase or bridge an unreliable time sequence.
                    points.clear()
                    points.append((now, temperature))
                else:
                    if temperature > points[-1][1]:
                        points.clear()
                    while points and changed - points[0][0] > 4 * 3600:
                        points.popleft()
                    points.append((changed, temperature))
            forecast = preheat_forecast(points, now, lag)
            if forecast is not None:
                result.update(forecast, source="cooling_fit")
                age = (now - points[-1][0]) / 60
                result["ready_above"] = age >= max(self._hold_minutes, 20)
                result["ready_below"] = age >= self._hold_minutes
                ready = result["ready_above"] if temperature >= target else result["ready_below"]
                result["preheat"] = (enabled and not coasting and ready
                                      and result["temperature"] < target - 1e-9)
            self._opening_target = target if result["preheat"] else None
        elif phase == "on":
            result["rising"] = self.warming.rising_from_low
            if self.warming.stop_temperature is not None:
                result.update(source="warming_fit", temperature=self.warming.stop_temperature,
                              rate_c_per_hour=self.warming.rise_rate_c_per_hour)
            elif self.warming.delivery_stop_temperature is not None:
                result.update(source="delivery_estimate", temperature=self.warming.delivery_stop_temperature)
            if (self._warm_stop_advance > 0 and temperature >= target - 0.35
                    and self.warming.confirmed_rise_c_per_hour is not None
                    and self.warming.confirmed_rise_c_per_hour >= 0.06
                    and self.warming.delivery_stop_temperature is not None
                    and self.warming.delivery_stop_temperature >= target - self._warm_stop_advance):
                result.update(advance_stop=True, source="delivery_estimate",
                              rate_c_per_hour=self.warming.confirmed_rise_c_per_hour,
                              temperature=self.warming.delivery_stop_temperature)
            if self._preheat_until is not None:
                if temperature < self._opening_low and changed > self._last_opening_drop:
                    self._opening_low = temperature
                    self._last_opening_drop = changed
                if (not enabled or target < self._opening_target or now >= self._preheat_until
                        or (temperature >= target and now - self._last_opening_drop >= 90 * 60)
                        or temperature - self._opening_low >= 0.1 - 1e-9):
                    self._preheat_until = None
                else:
                    self._opening_target = target
                    result["holding"] = True
        else:
            self._closed_readings.clear()
            self._opening_target = self._preheat_until = None
        return result
