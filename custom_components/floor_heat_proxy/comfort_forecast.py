"""Compare the next valve decisions for one room without operating equipment."""

from math import expm1, isfinite


_MINUTE = 60
_FRESH = 90 * _MINUTE
_MAX_REPORT_AGE = 240 * _MINUTE
_MAX_GAP = 5 * _MINUTE
_MAX_RATE = 0.5  # Limit extrapolation of sparse, quantized observations (°C/hour).
_EPS = 1e-8


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _round(value):
    return round(value, 3) if value is not None else None


class ComfortForecast:
    """A shadow request. Lag and heat delivery belong to the existing room model."""

    def __init__(self):
        self._key = None
        self._started = None
        self._last_tick = None
        self._point = None
        self._move = None
        self._report = None
        self._deficit = 0.0  # degree-minutes supported by successive reports

    def _observe(self, now, temperature, changed, reported, target, valve_on):
        # The carried room temperature anchors a new phase at the *phase start*.
        if self._point is None:
            self._point = (now, temperature)
        elif self._point[1] != temperature:
            timestamp, previous = self._point
            span = changed - timestamp
            self._move = None
            if span > 0:
                self._move = (changed, temperature - previous, span)
            self._point = (max(changed, timestamp), temperature)

        # A timer or an outdoor update never certifies an unchanged indoor value.
        # Credit only shortfall present at both ends of a real reporting interval.
        if self._report is None:
            self._report = (reported, temperature)
        elif reported > self._report[0]:
            old_time, old_temp = self._report
            minutes = (reported - max(old_time, self._started)) / _MINUTE
            if valve_on or minutes > _FRESH / _MINUTE or temperature > old_temp + _EPS:
                self._deficit = 0.0
            elif minutes > 0:
                shortfall = max(0.0, target - max(temperature, old_temp))
                self._deficit = min(120.0, self._deficit + shortfall * min(30, minutes))
            self._report = (reported, temperature)
        if temperature >= target - _EPS:
            self._deficit = 0.0

    def update(self, now, *, temperature, changed, reported, target, valve_on, enabled,
               valid, coasting, phase, residual_cap, weather, half_band=0.3,
               max_report_age=_MAX_REPORT_AGE):
        bounds_valid = _finite(target) and _finite(half_band) and half_band > 0
        result = {
            'action': 'unavailable', 'reason': 'invalid_input',
            'lower': _round(target - half_band) if bounds_valid else None,
            'upper': _round(target + half_band) if bounds_valid else None,
            'trough_open_now': None, 'trough_if_wait': None,
            'peak_close_now': None, 'peak_if_continue': None,
            'source': None, 'weather_used': False, 'rate_c_per_hour': None,
            'wait_minutes': None, 'deficit_degree_minutes': 0.0,
        }
        if not (valid and enabled and bounds_valid and _finite(max_report_age) and max_report_age > 0
                and type(valve_on) is bool
                and _finite(now) and _finite(temperature) and _finite(changed)
                and _finite(reported) and changed <= reported <= now and isinstance(phase, dict)
                and phase.get('phase', 'on' if valve_on else 'off') == ('on' if valve_on else 'off')
                and phase.get('observed', temperature) == temperature and phase.get('target', target) == target):
            self._key = None
            if not enabled:
                result['reason'] = 'disabled'
            return result
        key = (target, half_band, valve_on)
        if (key != self._key or self._last_tick is None or not 0 <= now - self._last_tick <= _MAX_GAP
                or (self._report is not None and reported < self._report[0])):
            self._started = now
            self._point = self._move = self._report = None
            self._deficit = 0.0
            self._key = key
        self._last_tick = now
        if now - reported > max_report_age:
            # Beyond the safety report-age limit, withdraw any recommendation.
            self._deficit = 0.0
            self._move = None
            result['reason'] = 'stale_room_report'
            return result
        if now - reported > _FRESH:
            # Beyond the 90-minute trend window, do not extrapolate cooling rates
            # or accumulate shortfall, while preserving the last genuine anchor
            # and allowing active heating or lower-bound protection to continue.
            self._deficit = 0.0
            self._move = None
        else:
            self._observe(now, temperature, changed, reported, target, valve_on)
        lag = phase.get('lag_minutes')
        if not _finite(lag) or not 0 < lag <= 240:
            result['reason'] = 'missing_response_lag'
            return result

        # Compare an actionable short delay with starting now; the consequence of
        # either action is evaluated through this *room's* response time.
        wait = max(10.0, min(30.0, lag / 2))
        result.update(wait_minutes=wait, deficit_degree_minutes=_round(self._deficit))
        if valve_on:
            self._open_valve(result, temperature, target, phase, residual_cap, wait)
        else:
            self._closed_valve(result, now, temperature, changed, target, phase, weather or {}, coasting,
                               lag, wait, half_band)
        return result

    def _closed_valve(self, result, now, temperature, changed, target, phase, weather, coasting,
                      lag, wait, half_band):
        result.update(action='wait', reason='within_band')
        if coasting:
            self._deficit = 0.0
            result.update(reason='residual_heat', deficit_degree_minutes=0.0)
            return

        move = self._move if self._move and now - self._move[0] <= _FRESH else None
        if move and move[1] > _EPS and temperature > target - 2 * half_band:
            result['reason'] = 'room_recovering'
            return

        rate = None
        weight = 0.0
        if (phase.get('source') == 'cooling_fit' and _finite(phase.get('rate_c_per_hour'))
                and phase['rate_c_per_hour'] < 0 and 0 <= now - changed <= _FRESH):
            rate = phase['rate_c_per_hour']
            result['source'] = 'cooling_fit'
            weight = 0.2 if weather.get('weather_used') else 0.0
        elif move and move[1] < -_EPS and 10 * _MINUTE <= move[2] <= 4 * 3600:
            # A held endpoint weakens the last measured fall without adding samples.
            rate = move[1] * 3600 / (move[2] + now - move[0])
            result['source'] = 'recent_drop'
            weight = 1 / 3
        if rate is not None:
            prior = weather.get('rate_c_per_hour')
            if weight and _finite(prior):
                rate = (1 - weight) * rate + weight * prior
                result['weather_used'] = weather.get('weather_used') is True
            rate = max(-_MAX_RATE, min(0.0, rate))
            trough_now = temperature + max(-0.5, rate * lag / 60)
            trough_wait = temperature + max(-0.5, rate * (lag + wait) / 60)
            result.update(rate_c_per_hour=_round(rate), trough_open_now=_round(trough_now),
                          trough_if_wait=_round(trough_wait))
            # The room thermometers report in 0.1°C steps. Allow half a step
            # for rounding at the lower bound, not a statistical confidence interval.
            resolution = phase.get('sensor_step', 0.1)
            margin = min(half_band / 2, resolution / 2) if _finite(resolution) and resolution > 0 else 0.0
            result['decision_margin_c'] = _round(margin)
            if trough_wait - margin <= target - half_band + _EPS and rate < 0:
                result.update(action='open', reason='trough_if_wait')
                return

        if temperature <= target - half_band + _EPS:
            result.update(action='open', reason='measured_lower_bound')
        elif self._deficit >= 0.5 * half_band * lag and temperature < target - _EPS:
            result.update(action='open', reason='sustained_shortfall')
        elif rate is None:
            result['reason'] = 'awaiting_room_evidence'

    @staticmethod
    def _open_valve(result, temperature, target, phase, residual_cap, wait):
        result.update(action='hold', reason='awaiting_heat_response')
        delivered = phase.get('delivered_heat_c')
        if not _finite(delivered) and phase.get('source') == 'delivery_estimate' and _finite(phase.get('temperature')):
            delivered = phase['temperature'] - temperature
        if _finite(delivered) and delivered > 0 and _finite(residual_cap) and residual_cap >= 0:
            delivered = min(delivered, residual_cap)
            peak = temperature + delivered
            result.update(peak_close_now=_round(peak), source='delivered_heat')
            if phase.get('heating_confirmed'):
                rate = phase.get('confirmed_rise_c_per_hour')
                if not _finite(rate) and phase.get('source') == 'warming_fit':
                    rate = phase.get('rate_c_per_hour')
                charge = phase.get('charge_minutes', 30.0)
                if _finite(charge) and charge > 0:
                    extra = (residual_cap - delivered) * -expm1(-wait / charge)
                    # Without an observed rise, project only additional stored heat.
                    warming = min(_MAX_RATE, max(0.0, rate)) if _finite(rate) else 0.0
                    result.update(peak_if_continue=_round(peak + warming * wait / 60 + extra),
                                  rate_c_per_hour=_round(warming) if _finite(rate) else None)
            if result['peak_if_continue'] is not None and result['peak_if_continue'] >= result['upper']:
                result.update(action='close', reason='peak_if_continue')
            elif peak >= target - _EPS:
                result.update(action='close', reason='coast_to_target')
            else:
                result['reason'] = 'peak_below_target'
        if temperature >= target - _EPS:
            result.update(action='close', reason='measured_target')
