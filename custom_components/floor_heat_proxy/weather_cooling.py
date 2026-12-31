"""Per-room estimates of passive temperature drift, optionally informed by outdoor air."""

from __future__ import annotations

from collections import deque
from math import isfinite
from statistics import fmean


_MIN_SPAN = 30 * 60
_MAX_SPAN = 3 * 3600
_MAX_CALLBACK_GAP = 5 * 60
_MAX_AGE = 30 * 86400
_MAX_SAMPLES = 96
_MAX_RATE = 2.0  # °C/h: reject abrupt disturbances in either direction.


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _gap(temperature, outdoor):
    if _number(temperature) and -10 <= temperature <= 50 and _number(outdoor) and -90 <= outdoor <= 65:
        return temperature - outdoor
    return None


class WeatherCooling:
    """Learn signed rates from consecutive nonoverlapping valve-off intervals.

    `changed` identifies a genuine room-sensor report. The caller supplies
    fresh °C inputs, or None when unavailable. A sample uses only the outdoor
    temperature known at its start, exactly as for a live forecast. Timers
    maintain continuity, but a held or stale reading never closes a sample.
    """

    def __init__(self):
        self._samples = deque(maxlen=_MAX_SAMPLES)
        self._now = None
        self._eligible_since = None
        self._last_report = None
        self._anchor = None
        self._refresh_fit()

    def _refresh_fit(self):
        # Completed samples are (end, signed rate, initial indoor-outdoor
        # difference, baseline absolute error, weather absolute error).
        self._mean = fmean(s[1] for s in self._samples) if len(self._samples) >= 3 else None
        self._fit = None
        matched = [(s[2], s[1]) for s in self._samples if s[2] is not None]
        if len(matched) >= 8:
            mean_gap = fmean(gap for gap, _ in matched)
            mean_rate = fmean(rate for _, rate in matched)
            variance = fmean((gap - mean_gap) ** 2 for gap, _ in matched)
            if variance >= 2.25:  # °C²; weather varied enough to estimate sensitivity.
                covariance = fmean((gap - mean_gap) * (rate - mean_rate) for gap, rate in matched)
                # Shrink uncertain slopes, and require a colder outside to
                # imply a lower indoor rate before making a weather prediction.
                slope = covariance / (variance + 2.25)
                if slope < 0:
                    gaps = [gap for gap, _ in matched]
                    self._fit = mean_gap, mean_rate, slope, min(gaps), max(gaps)

        errors = [(s[3], s[4]) for s in self._samples if s[3] is not None]
        self._validation_count = len(errors)
        self._baseline_mae = fmean(e[0] for e in errors) if errors else None
        self._weather_mae = fmean(e[1] for e in errors) if errors else None

    def _candidate(self, gap):
        if gap is None or self._fit is None:
            return None
        center, rate, slope, low, high = self._fit
        if not low <= gap <= high:
            return None
        return max(-_MAX_RATE, min(_MAX_RATE, rate + slope * (gap - center)))

    def estimate(self, temperature, outdoor):
        gap = _gap(temperature, outdoor)
        candidate = self._candidate(gap)
        # Compare forecasts made before their outcome was observed. Require
        # both a material absolute improvement and a relative one.
        use_weather = (candidate is not None and self._validation_count >= 6
                       and self._weather_mae + 0.005 <= self._baseline_mae * 0.95)
        return {
            "rate_c_per_hour": candidate if use_weather else self._mean,
            "baseline_rate_c_per_hour": self._mean,
            "weather_candidate_rate_c_per_hour": candidate,
            "weather_used": use_weather,
            "sample_count": len(self._samples),
            "weather_validation_count": self._validation_count,
            "weather_mae": self._weather_mae,
            "baseline_mae": self._baseline_mae,
        }

    def _break_segment(self):
        self._eligible_since = None
        self._last_report = None
        self._anchor = None

    def update(self, now, *, temperature, changed, outdoor, eligible):
        """Call on every tick. Return true only if persisted samples changed."""
        if not _number(now):
            self._break_segment()
            return False
        dirty = False
        if self._now is not None and now < self._now:
            # A reversed clock must not expose information from its future.
            while self._samples and self._samples[-1][0] > now:
                self._samples.pop()
                dirty = True
        if self._now is not None and not 0 <= now - self._now <= _MAX_CALLBACK_GAP:
            self._break_segment()
        self._now = now
        while self._samples and now - self._samples[0][0] > _MAX_AGE:
            self._samples.popleft()
            dirty = True
        if dirty:
            self._refresh_fit()
        if (eligible is not True or not _number(temperature) or not -10 <= temperature <= 50
                or not _number(changed) or changed > now):
            self._break_segment()
            return dirty
        if self._eligible_since is None:
            self._eligible_since = now
        if self._last_report is not None and changed <= self._last_report[0]:
            if self._last_report != (changed, temperature):
                self._break_segment()
            return dirty
        if changed < self._eligible_since or now - changed > _MAX_CALLBACK_GAP:
            return dirty
        self._last_report = (changed, temperature)
        gap = _gap(temperature, outdoor)
        if self._anchor is not None:
            start, first_temp, first_gap, baseline, candidate = self._anchor
            span = changed - start
            if span < _MIN_SPAN:
                return dirty
            rate = (temperature - first_temp) * 3600 / span
            if span <= _MAX_SPAN and abs(rate) <= _MAX_RATE:
                base_error = abs(rate - baseline) if candidate is not None else None
                weather_error = abs(rate - candidate) if candidate is not None else None
                self._samples.append((changed, rate, first_gap, base_error, weather_error))
                self._refresh_fit()
                dirty = True
        self._anchor = changed, temperature, gap, self._mean, self._candidate(gap)
        return dirty

    def export_state(self):
        """Only completed samples survive a restart."""
        return {"version": 1, "samples": [list(s) for s in self._samples]}

    def restore_state(self, data, now):
        if (not _number(now) or not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or not isinstance(data.get("samples"), list)
                or len(data["samples"]) > _MAX_SAMPLES):
            return False
        restored = deque(maxlen=_MAX_SAMPLES)
        previous = None
        for row in data["samples"]:
            if not isinstance(row, list) or len(row) != 5:
                return False
            ended, rate, gap, baseline_error, weather_error = row
            if (not _number(ended) or ended > now or (previous is not None and ended <= previous)
                    or not _number(rate) or abs(rate) > _MAX_RATE
                    or (gap is not None and (not _number(gap) or abs(gap) > 150))
                    or (baseline_error is None) != (weather_error is None)
                    or (weather_error is not None and gap is None)
                    or any(e is not None and (not _number(e) or not 0 <= e <= 2 * _MAX_RATE)
                           for e in (baseline_error, weather_error))):
                return False
            if now - ended <= _MAX_AGE:
                restored.append(tuple(row))
            previous = ended
        self._samples = restored
        self._break_segment()
        self._now = now
        self._refresh_fit()
        return True
