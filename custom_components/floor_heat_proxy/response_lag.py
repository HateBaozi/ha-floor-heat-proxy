"""Estimate one room's time from opening a valve to a measured temperature trough."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from statistics import median


_MINUTE = 60
_MAX_SAMPLE_AGE = 30 * 86400
_MAX_SAMPLES = 7
_EPSILON = 1e-7


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


@dataclass
class _Opening:
    opened_at: float
    low: float
    low_at: float
    outdoor: float | None
    heated_seconds: float = 0
    rise_at: float | None = None
    first_rise_temperature: float | None = None
    closed_at: float | None = None


class RoomResponseLag:
    """Observe room events and clock ticks. All times are UTC epoch seconds.

    Only completed, bounded observations survive restarts. A room needs an
    observed off→on transition and a preceding cooling trend to begin a sample.
    Output times are minutes. A seed of zero disables use of the estimate.
    """

    def __init__(self, seed_minutes):
        if not _finite(seed_minutes) or not 0 <= seed_minutes <= 240:
            raise ValueError("seed_minutes must be between 0 and 240")
        self.seed_minutes = float(seed_minutes)
        self._samples = deque(maxlen=_MAX_SAMPLES)
        self._reset_observation()

    def _reset_observation(self):
        self._opening = None
        self._last_time = None
        self._last_valve = None
        self._was_heating = False
        self._off_since = None
        self._target = None
        self._target_since = None
        self._temperature = None
        self._change_time = None
        self._drop_at = None

    def observe(self, now, *, temperature, reported_at, valve, heating, target,
                valid, cooling=None, outdoor=None):
        """Return a completed sample once, if this observation confirms a trough.

        reported_at is the timestamp of the source temperature change. Polls
        with the same temperature cannot establish a fall or a rebound.
        cooling=False optionally vetoes enrollment of a new cycle.
        """
        if (not _finite(now) or not _finite(temperature) or not _finite(reported_at)
                or reported_at > now or type(valve) is not bool or not _finite(target)
                or valid is not True):
            self._reset_observation()
            return None
        if self._last_time is not None and not 0 <= now - self._last_time <= 5 * _MINUTE:
            self._reset_observation()
        if self._target != target:
            self._opening = None
            self._target = target
            self._target_since = now

        changed = self._temperature != temperature
        if changed:
            if self._change_time is not None and reported_at <= self._change_time:
                # Arrival out of order cannot supply a time for an independent change.
                self._reset_observation()
                return None
            # Enroll only from a fall already observed while this valve was
            # closed. A lower reading arriving with the opening cannot by
            # itself establish the direction before opening.
            if self._temperature is None or temperature >= self._temperature:
                self._drop_at = None
            elif valve is False and self._last_valve is False:
                self._drop_at = (reported_at if reported_at > self._off_since
                                 and reported_at - self._change_time <= 4 * 3600 else None)
            self._temperature = temperature
            self._change_time = reported_at

        if self._last_valve is False and valve:
            self._opening = None
            if (self._off_since is not None and now - self._off_since >= 3600
                    and now - self._target_since >= 15 * _MINUTE
                    and self._drop_at is not None and 0 < now - self._drop_at <= 90 * _MINUTE
                    and cooling is not False):
                self._opening = _Opening(now, temperature, now, outdoor if _finite(outdoor) else None)
        if valve:
            self._off_since = None
            self._drop_at = None
        elif self._last_valve is not False:
            self._off_since = now
            self._drop_at = None
            if self._opening is not None:
                self._opening.closed_at = now

        cycle = self._opening
        if cycle is not None and self._was_heating:
            cycle.heated_seconds += now - self._last_time
        self._last_valve = valve
        self._last_time = now
        self._was_heating = valve and heating is True

        if cycle is None:
            return None
        if now - cycle.opened_at > 8 * 3600:
            self._opening = None
            return None

        if changed and reported_at >= cycle.opened_at:
            if temperature <= cycle.low + _EPSILON:
                cycle.low = temperature
                cycle.low_at = reported_at
                cycle.rise_at = None
                cycle.first_rise_temperature = None
            elif temperature < cycle.low + 0.1 - _EPSILON:
                cycle.rise_at = None
                cycle.first_rise_temperature = None
            elif cycle.rise_at is None and valve:
                if cycle.heated_seconds < 5 * _MINUTE:
                    # The upturn preceded verified heating for this cycle.
                    self._opening = None
                    return None
                cycle.rise_at = reported_at
                cycle.first_rise_temperature = temperature

        if cycle.rise_at is None or cycle.rise_at == cycle.closed_at:
            if cycle.closed_at is not None:
                self._opening = None
            return None
        # Once the valve closes, only persistence of the pre-close rise can
        # confirm the trough. A timer can first observe that persistence just
        # after the 20-minute mark; a gap over five minutes already reset it.
        second_rise_while_open = (
            valve and temperature >= cycle.first_rise_temperature + 0.1 - _EPSILON
        )
        if now - cycle.rise_at < 20 * _MINUTE and not second_rise_while_open:
            return None

        self._opening = None
        if cycle.rise_at - cycle.low_at > 240 * _MINUTE:
            return None
        lower = (cycle.low_at - cycle.opened_at) / _MINUTE
        upper = (cycle.rise_at - cycle.opened_at) / _MINUTE
        sample = {
            "opened_at": cycle.opened_at,
            "confirmed_at": now,
            "lower_minutes": lower,
            "upper_minutes": upper,
            "lag_minutes": max(5.0, min(240.0, (lower + upper) / 2)),
            "outdoor": cycle.outdoor,
        }
        self._samples.append(sample)
        return dict(sample)

    def _recent(self, now):
        return [s for s in self._samples if 0 <= now - s["confirmed_at"] <= _MAX_SAMPLE_AGE]

    def count(self, now):
        return len(self._recent(now))

    def minutes(self, now):
        """Recent room median, using the configured seed while history is sparse."""
        if self.seed_minutes == 0:
            return 0
        values = [s["lag_minutes"] for s in self._recent(now)]
        values.extend([self.seed_minutes] * max(0, 3 - len(values)))
        return int(median(values) + 0.5)

    def export_state(self):
        return {"version": 1, "samples": [dict(s) for s in self._samples]}

    def restore_state(self, data, now):
        """Restore completed cycles only. Ignore malformed or future histories."""
        if (not _finite(now) or not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or not isinstance(data.get("samples"), list)
                or len(data["samples"]) > _MAX_SAMPLES):
            return False
        samples = []
        previous = None
        keys = {"opened_at", "confirmed_at", "lower_minutes", "upper_minutes", "lag_minutes", "outdoor"}
        for s in data["samples"]:
            if (not isinstance(s, dict) or set(s) != keys
                    or not all(_finite(s[k]) for k in keys - {"outdoor"})
                    or (s["outdoor"] is not None and not _finite(s["outdoor"]))):
                return False
            opened, confirmed = s["opened_at"], s["confirmed_at"]
            low, high = s["lower_minutes"], s["upper_minutes"]
            if (confirmed > now or not 0 <= confirmed - opened <= 8 * 3600
                    or not 0 <= low <= high <= (confirmed - opened) / _MINUTE + _EPSILON
                    or high - low > 240 + _EPSILON
                    or abs(s["lag_minutes"] - max(5.0, min(240.0, (low + high) / 2))) > _EPSILON
                    or (previous is not None and opened <= previous)):
                return False
            previous = confirmed
            if now - confirmed <= _MAX_SAMPLE_AGE:
                samples.append(dict(s))
        self._samples = deque(samples, maxlen=_MAX_SAMPLES)
        self._reset_observation()
        return True
