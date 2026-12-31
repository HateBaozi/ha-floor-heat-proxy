"""Estimate temperature rise within the current, observed open-valve period."""

from collections import deque
from itertools import combinations
from math import exp, expm1, isfinite
from statistics import median


class WarmResponse:
    """Fit independent heating-phase readings and track this opening's heat input."""

    def __init__(self, horizon_minutes=25, charge_minutes=30, decay_minutes=60):
        if not (charge_minutes > 0 and decay_minutes > 0):
            raise ValueError("Charge and decay times must be positive")
        self.horizon_minutes = horizon_minutes
        self.charge_minutes = charge_minutes
        self.decay_minutes = decay_minutes
        self._points = deque(maxlen=12)
        self._last_seen = None
        self._paused_at = None
        self._paused_value = None
        self._reset_opening()
        self._clear_forecast()

    @property
    def sample_count(self):
        return len(self._points)

    def _clear_forecast(self):
        self.stop_temperature = None
        self.rise_rate_c_per_hour = None
        self.observed_temperature = None
        self.rising_from_low = False
        self.confirmed_rise_c_per_hour = None
        self.delivery_stop_temperature = None

    def _reset_fit(self):
        self._points.clear()
        self._anchor = None
        self._since = None
        self._last_source = None

    def _reset_opening(self):
        self._reset_fit()
        self.delivered_heat_c = 0.0
        self._was_heating = False
        self._paused_at = None
        self._paused_value = None

    def _advance_delivery(self, elapsed, cap):
        # Integration credits the known state preceding the interval.
        self.delivered_heat_c = min(self.delivered_heat_c, cap)
        if self._was_heating:
            fraction = -expm1(-elapsed / (60 * self.charge_minutes))
            self.delivered_heat_c += (cap - self.delivered_heat_c) * fraction
        else:
            self.delivered_heat_c *= exp(-elapsed / (60 * self.decay_minutes))

    def update(self, now, *, temperature, source_changed, valve_on, heating_confirmed,
               valid, opened=False, horizon_minutes=None, residual_cap=0.25):
        """Evaluate current state; clocks are UTC epoch seconds."""
        self._clear_forecast()
        if horizon_minutes is not None:
            self.horizon_minutes = horizon_minutes
        phase_start = (opened or self._last_seen is None or now < self._last_seen
                       or now - self._last_seen > 180)
        elapsed = 0 if phase_start else now - self._last_seen
        self._last_seen = now
        if phase_start:
            self._reset_opening()
        if not (valid and valve_on is True and temperature is not None and isfinite(temperature)
                and source_changed is not None and isfinite(source_changed)
                and source_changed <= now and residual_cap is not None
                and isfinite(residual_cap) and residual_cap >= 0):
            self._reset_opening()
            return

        self._advance_delivery(elapsed, residual_cap)
        if self.delivered_heat_c > 0:
            self.delivery_stop_temperature = temperature + self.delivered_heat_c
        self._was_heating = heating_confirmed is True

        # Brief pump cycling with an uninterrupted valve and unchanged source
        # preserves earlier genuine points. Never fit a reading from the pause.
        if not self._was_heating:
            if self._paused_at is None:
                if self._last_source is not None and temperature != self._last_source[1]:
                    self._reset_fit()
                self._paused_at, self._paused_value = now, temperature
            if now - self._paused_at > 15 * 60 or temperature != self._paused_value:
                self._reset_fit()
            self._since = None
            return
        if self._paused_at is not None:
            if now - self._paused_at > 15 * 60 or temperature != self._paused_value:
                self._reset_fit()
            self._paused_at = self._paused_value = None
        if self._since is None:
            self._since = now
        self._observe(now, temperature, source_changed)
        self._estimate(now, temperature)

    def _observe(self, now, value, changed):
        # The value visible at delivery onset is a reference clocked at NOW.
        # Its old source timestamp is never admitted as a regression sample.
        if self._anchor is None and now - changed <= 90 * 60:
            self._anchor = (now, value)
        if changed < self._since:
            return
        if self._last_source:
            previous_time, previous_value = self._last_source
            if changed < previous_time or (changed == previous_time and value != previous_value):
                self._reset_fit()
                self._since = now
                return
            if value == previous_value:
                return
            if value < previous_value:
                self._points.clear()
                self._anchor = (changed, value)
        elif self._anchor and value < self._anchor[1]:
            self._anchor = (changed, value)
        self._last_source = (changed, value)
        self._points.append((changed, value))

    def _estimate(self, now, value):
        while self._points and now - self._points[0][0] > 3 * 3600:
            self._points.popleft()
        if not self._points:
            return
        last_time, last_value = self._points[-1]
        if last_value != value or now - last_time > 3600:
            return
        self.observed_temperature = value
        first_time, first_value = self._points[0]
        self.rising_from_low = len(self._points) >= 2 and value-first_value >= .1-1e-9

        anchor = self._anchor
        if anchor is None or last_time-anchor[0] > 3*3600:
            anchor = self._points[0]
        span = last_time - anchor[0]
        if span >= 15 * 60 and value-anchor[1] >= .1-1e-9:
            self.confirmed_rise_c_per_hour = (value-anchor[1])*3600/span
        if (len(self._points) < 3 or last_time - first_time < 15 * 60
                or last_value - first_value < .2-1e-9):
            return
        # Median pairwise slope reduces sensitivity to irregular radio reports.
        slopes = [(y2-y1)*3600/(t2-t1)
                  for (t1,y1),(t2,y2) in combinations(self._points,2)]
        self.rise_rate_c_per_hour = median(slopes)
        horizon = self.horizon_minutes
        if horizon is not None and isfinite(horizon) and horizon > 0:
            self.stop_temperature = last_value + min(.35, self.rise_rate_c_per_hour * min(horizon,45)/60)
