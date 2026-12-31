"""Timestamped temperature trend and a bounded residual-heat estimate.

This module deliberately has no Home Assistant dependency. ``heating=True``
means the caller has confirmed actual heat delivery, not merely a valve demand.
Temperature samples are admitted about once per minute (one second of timer
tolerance); every event still advances the residual estimate using the
*previous* heating state. Invalid or unobserved intervals are conservatively
treated as cooling intervals.
"""

from __future__ import annotations

from collections import deque
import math
from numbers import Real


_SAMPLE_SECONDS = 60.0
_TIMER_TOLERANCE_SECONDS = 1.0
_MIN_SAMPLE_SECONDS = _SAMPLE_SECONDS - _TIMER_TOLERANCE_SECONDS
_SETTLING_SECONDS = 120.0 - _TIMER_TOLERANCE_SECONDS
_GAP_SECONDS = 300.0
_HISTORY_SECONDS = 1860.0
_MAX_SLOPE = 0.05
_EPSILON = 1e-9
_STATE_VERSION = 1


def _number(value):
    """Accept finite numeric values (including HA numeric strings), not booleans."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _parameter(name, value, *, positive=False):
    result = _number(value)
    if result is None or result < 0 or (positive and result == 0):
        raise ValueError(f"{name} must be finite and {'positive' if positive else 'nonnegative'}")
    return result


def _temperature(value):
    value = _number(value)
    return value if value is not None and -10 <= value <= 50 else None


def _json_number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and _number(value) is not None


class ThermalModel:
    """One room's rolling OLS trend and exponentially charged/decayed heat.

    Timestamps are UTC epoch seconds. Times and slopes use minutes, and all
    temperatures/deltas use Celsius. Parameter errors raise ``ValueError``;
    invalid measurements instead produce an unavailable prediction.
    """

    def __init__(self, charge_minutes=30, decay_minutes=60,
                 trend_smoothing_minutes=3, max_correction=1.0):
        self.charge_minutes = _parameter("charge_minutes", charge_minutes, positive=True)
        self.decay_minutes = _parameter("decay_minutes", decay_minutes, positive=True)
        self.trend_smoothing_minutes = _parameter(
            "trend_smoothing_minutes", trend_smoothing_minutes)
        self.max_correction = _parameter("max_correction", max_correction)
        self._samples = deque()
        self._last_timestamp = None
        self._accepted = None
        self._candidate = None
        self._trend = None
        self._trend_timestamp = None
        self._residual = 0.0
        self._cap = 0.25
        self._heating = False
        self._input_valid = False

    def _clear_trend(self):
        self._samples.clear()
        self._trend = None
        self._trend_timestamp = None

    def _advance_residual(self, seconds, heating):
        if seconds <= 0:
            return
        if heating:
            fraction = -math.expm1(-(seconds / 60) / self.charge_minutes)
            self._residual += (self._cap - self._residual) * fraction
        else:
            self._residual *= math.exp(-(seconds / 60) / self.decay_minutes)
        self._residual = min(self._cap, max(0.0, self._residual))

    def _accept_measurement(self, timestamp, temperature):
        """Quarantine abrupt jumps until stable elapsed-time evidence exists."""
        if self._candidate is not None:
            if self._accepted is not None and abs(temperature - self._accepted[1]) <= 0.3 + _EPSILON:
                self._candidate = None
                return True
            candidate = self._candidate
            if abs(temperature - candidate["temperature"]) > 0.3 + _EPSILON:
                self._candidate = {
                    "start": timestamp, "last_sample": timestamp,
                    "temperature": temperature, "count": 1,
                }
                return False
            if timestamp - candidate["last_sample"] >= _MIN_SAMPLE_SECONDS:
                candidate["count"] += 1
                candidate["last_sample"] = timestamp
            if timestamp - candidate["start"] >= _SETTLING_SECONDS and candidate["count"] >= 3:
                self._candidate = None
                self._clear_trend()
                return True
            return False
        if self._accepted is not None:
            elapsed_minutes = (timestamp - self._accepted[0]) / 60
            difference = abs(temperature - self._accepted[1])
            rate = difference / elapsed_minutes if elapsed_minutes > 0 else math.inf
            if difference > 0.8 + _EPSILON and rate > 0.3 + _EPSILON:
                self._candidate = {
                    "start": timestamp, "last_sample": timestamp,
                    "temperature": temperature, "count": 1,
                }
                return False
        return True

    def _slope(self, timestamp, minutes, minimum_samples, minimum_coverage):
        samples = [(t, value) for t, value in self._samples if t >= timestamp - minutes * 60]
        if (len(samples) < minimum_samples
                or samples[-1][0] - samples[0][0] < minimum_coverage * 60):
            return None
        # Relative timestamps avoid cancellation from large Unix epoch values.
        xs = [(t - timestamp) / 60 for t, _ in samples]
        ys = [value for _, value in samples]
        mean_x = math.fsum(xs) / len(xs)
        mean_y = math.fsum(ys) / len(ys)
        variance = math.fsum((x - mean_x) ** 2 for x in xs)
        return math.fsum((x - mean_x) * (y - mean_y)
                         for x, y in zip(xs, ys)) / variance

    def _result(self, temperature, quality, slope_10m=None, slope_30m=None, horizon=25):
        valid = temperature is not None and quality not in ("invalid", "settling")
        trend_delta = (self._trend or 0.0) * horizon if valid else None
        predicted = None
        if valid:
            # Rising temperature already includes some stored heat. Only add the
            # part of the residual estimate not accounted for by that rise.
            correction = trend_delta + max(0.0, self._residual - max(0.0, trend_delta))
            correction = min(self.max_correction, max(-self.max_correction, correction))
            predicted = temperature + correction
        return {
            "input_valid": valid,
            "quality": quality,
            "slope_10m": slope_10m,
            "slope_30m": slope_30m,
            "trend_slope": self._trend if valid else None,
            "residual_temperature": self._residual,
            "trend_delta": trend_delta,
            "predicted_temperature": predicted,
            "sample_count": len(self._samples),
            "coverage_minutes": ((self._samples[-1][0] - self._samples[0][0]) / 60
                                 if self._samples else 0.0),
            "heating_confirmed": self._heating,
        }

    def update(self, timestamp, temperature, heating, *, horizon_minutes=25,
               residual_cap=0.25, source_valid=True):
        """Advance once at a real event time and return prediction diagnostics."""
        horizon = _parameter("horizon_minutes", horizon_minutes)
        self._cap = _parameter("residual_cap", residual_cap)
        self._residual = min(self._cap, self._residual)
        timestamp = _number(timestamp)
        if timestamp is None:
            self._clear_trend()
            self._accepted = self._candidate = None
            self._input_valid = self._heating = False
            return self._result(None, "invalid")

        seconds = 0.0 if self._last_timestamp is None else timestamp - self._last_timestamp
        discontinuity = seconds < 0 or seconds > _GAP_SECONDS
        if discontinuity:
            self._clear_trend()
            self._accepted = self._candidate = None
        temperature = _temperature(temperature) if source_valid is True else None
        if temperature is None:
            self._advance_residual(max(0.0, seconds), False)
            self._last_timestamp = timestamp
            self._clear_trend()
            self._accepted = self._candidate = None
            self._input_valid = self._heating = False
            return self._result(None, "invalid")

        accepted = self._accept_measurement(timestamp, temperature)
        # Quarantined events advance the heat clock, but are not observations
        # supporting a temperature trend. Returning to the old level after a
        # long quarantine must not bridge that unobserved interval with OLS.
        if accepted and (
            (self._accepted is not None and timestamp - self._accepted[0] > _GAP_SECONDS)
            or (self._samples and timestamp - self._samples[-1][0] > _GAP_SECONDS)
        ):
            self._clear_trend()
        self._advance_residual(max(0.0, seconds), self._heating and accepted and not discontinuity)
        self._last_timestamp = timestamp
        self._input_valid = accepted
        self._heating = heating is True and accepted
        while self._samples and self._samples[0][0] < timestamp - _HISTORY_SECONDS:
            self._samples.popleft()
        if not accepted:
            return self._result(None, "settling")

        self._accepted = (timestamp, temperature)
        if not self._samples or timestamp - self._samples[-1][0] >= _MIN_SAMPLE_SECONDS:
            self._samples.append((timestamp, temperature))
        slope_10m = self._slope(timestamp, 10, 6, 5)
        slope_30m = self._slope(timestamp, 30, 16, 15)
        if slope_10m is not None and slope_30m is not None:
            raw_trend = 0.7 * slope_10m + 0.3 * slope_30m
        else:
            raw_trend = slope_10m if slope_10m is not None else slope_30m
        if raw_trend is not None:
            raw_trend = min(_MAX_SLOPE, max(-_MAX_SLOPE, raw_trend))
            if self._trend is None or self.trend_smoothing_minutes == 0:
                self._trend = raw_trend
            else:
                elapsed = max(0.0, timestamp - self._trend_timestamp)
                fraction = -math.expm1(-(elapsed / 60) / self.trend_smoothing_minutes)
                self._trend += (raw_trend - self._trend) * fraction
            self._trend_timestamp = timestamp
        else:
            self._trend = self._trend_timestamp = None
        return self._result(temperature, "ready" if raw_trend is not None else "warming_up",
                            slope_10m, slope_30m, horizon)

    def export_state(self):
        """Return a small JSON-safe snapshot; a transient spike is not persisted."""
        valid = self._input_valid and self._candidate is None
        return {
            "version": _STATE_VERSION,
            "last_timestamp": self._last_timestamp,
            "samples": [list(sample) for sample in self._samples] if valid else [],
            "accepted": list(self._accepted) if valid and self._accepted is not None else None,
            "trend": self._trend if valid else None,
            "trend_timestamp": self._trend_timestamp if valid else None,
            "residual": self._residual,
            "cap": self._cap,
        }

    def restore_state(self, data, now):
        """Validate atomically, retain recent history and only decay over downtime.

        A restart never proves continued heat delivery. The first subsequent
        observation establishes the heating state for *future* intervals only.
        """
        now = _number(now)
        required = {"version", "last_timestamp", "samples", "accepted", "trend",
                    "trend_timestamp", "residual", "cap"}
        if (now is None or not isinstance(data, dict) or set(data) != required
                or type(data["version"]) is not int or data["version"] != _STATE_VERSION):
            return False
        last = data["last_timestamp"]
        residual, cap = data["residual"], data["cap"]
        if (not all(_json_number(value) for value in (last, residual, cap))
                or last > now or residual < 0 or cap < 0 or residual > cap):
            return False
        samples = data["samples"]
        if not isinstance(samples, list) or len(samples) > 32:
            return False
        previous = None
        for sample in samples:
            if (not isinstance(sample, list) or len(sample) != 2
                    or not all(_json_number(value) for value in sample)
                    or _temperature(sample[1]) is None
                    or not last - _HISTORY_SECONDS <= sample[0] <= last
                    or (previous is not None and not _MIN_SAMPLE_SECONDS <= sample[0] - previous <= _GAP_SECONDS)):
                return False
            previous = sample[0]
        accepted = data["accepted"]
        if accepted is not None:
            if (not isinstance(accepted, list) or len(accepted) != 2
                    or not all(_json_number(value) for value in accepted)
                    or _temperature(accepted[1]) is None or not last - _GAP_SECONDS <= accepted[0] <= last
                    or not samples or not 0 <= accepted[0] - samples[-1][0] < _MIN_SAMPLE_SECONDS):
                return False
        elif samples:
            return False
        trend, trend_timestamp = data["trend"], data["trend_timestamp"]
        if trend is not None:
            if (not _json_number(trend) or abs(trend) > _MAX_SLOPE
                    or not _json_number(trend_timestamp)
                    or not last - _GAP_SECONDS <= trend_timestamp <= last
                    or accepted is None or trend_timestamp != accepted[0]):
                return False
            supported = False
            for minutes, count, coverage in ((10, 6, 5), (30, 16, 15)):
                window = [sample for sample in samples if sample[0] >= trend_timestamp - minutes * 60]
                if len(window) >= count and window[-1][0] - window[0][0] >= coverage * 60:
                    supported = True
            if not supported:
                return False
        elif trend_timestamp is not None:
            return False

        self._clear_trend()
        self._candidate = None
        self._accepted = None
        self._last_timestamp = now
        self._cap = float(cap)
        self._residual = float(residual)
        self._advance_residual(now - last, False)
        self._heating = self._input_valid = False
        if (now - last <= _GAP_SECONDS and accepted is not None
                and now - accepted[0] <= _GAP_SECONDS):
            self._samples = deque((float(t), float(value)) for t, value in samples if t >= now - 1800)
            self._accepted = (float(accepted[0]), float(accepted[1]))
            self._input_valid = True
            if (trend is not None and (self._slope(now, 10, 6, 5) is not None
                                       or self._slope(now, 30, 16, 15) is not None)):
                self._trend = float(trend)
                self._trend_timestamp = float(trend_timestamp)
        return True
