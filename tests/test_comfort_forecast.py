"""Causal comfort-band estimates for sparse reports and binary floor-heating valves."""

import importlib.util
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / 'custom_components/floor_heat_proxy/comfort_forecast.py'
SPEC = importlib.util.spec_from_file_location('floor_heat_comfort_forecast', MODULE)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
ComfortForecast = module.ComfortForecast


class ComfortTests(unittest.TestCase):
    def setUp(self):
        self.model = ComfortForecast()
        self.now = 100_000
        self.inputs = dict(temperature=21.9, target=22.0, reported=self.now, changed=self.now,
                           valve_on=False, enabled=True, valid=True, coasting=False,
                           phase={'lag_minutes': 55}, weather={}, residual_cap=0.25)

    def evaluate(self, **changes):
        self.inputs.update(changes)
        return self.model.update(self.now, **self.inputs)

    def wait(self, minutes):
        for _ in range(minutes):
            self.now += 60
            result = self.evaluate()
        return result

    def observe(self, temperature):
        if temperature != self.inputs['temperature']:
            self.inputs['changed'] = self.now
        return self.evaluate(temperature=temperature, reported=self.now)

    def test_two_point_drop_to_218_after_close_warns_before_lower_boundary(self):
        self.evaluate(coasting=True)
        self.wait(55)
        self.inputs['coasting'] = False
        result = self.observe(21.8)
        self.assertEqual((result['action'], result['reason']), ('open', 'trough_if_wait'))
        self.assertAlmostEqual(result['trough_open_now'], 21.7, places=2)
        self.assertLess(result['trough_if_wait'], result['trough_open_now'])
        self.assertIsNone(result['peak_close_now'])

    def test_new_genuine_report_after_long_gap_allows_weak_two_point_estimate(self):
        self.observe(22.0)
        # Past the 90-min trend window (but within 240-min safety cap), closed-valve
        # above lower bound waits without extrapolating stale slopes.
        self.assertEqual(self.wait(220)['action'], 'wait')
        result = self.observe(21.8)
        self.assertEqual(result['action'], 'open')
        self.assertEqual(result['deficit_degree_minutes'], 0)
        self.assertEqual(result['source'], 'recent_drop')
        self.assertAlmostEqual(result['trough_if_wait'], 21.725, places=2)

    def test_prior_affects_valid_two_point_estimate_and_keeps_weather_optional(self):
        self.evaluate()
        self.wait(40)
        indoor = self.observe(21.8)
        weather = self.evaluate(weather={'rate_c_per_hour': -0.4, 'weather_used': True})
        self.assertTrue(weather['weather_used'])
        self.assertLess(weather['trough_if_wait'], indoor['trough_if_wait'])
        self.assertEqual(weather['source'], 'recent_drop')
        self.assertEqual(self.evaluate(weather={}), indoor)

    def test_live_strong_fit_can_preheat_at_target_but_weather_alone_cannot_call(self):
        self.inputs['temperature'] = 22.0
        self.assertEqual(self.evaluate(weather={'rate_c_per_hour': -0.4, 'weather_used': True})['action'], 'wait')
        phase = {'lag_minutes': 90, 'source': 'cooling_fit', 'rate_c_per_hour': -0.3}
        result = self.evaluate(phase=phase, weather={})
        self.assertEqual(result['action'], 'open')
        self.assertEqual(result['source'], 'cooling_fit')
        self.assertIsNone(self.evaluate(coasting=True)['trough_open_now'])

    def test_deficit_uses_independent_reports_and_resets_on_recovery(self):
        self.observe(21.8)
        self.wait(45)
        self.assertEqual(self.evaluate()['deficit_degree_minutes'], 0)
        self.assertEqual(self.observe(21.8)['deficit_degree_minutes'], 6)
        self.wait(20)
        result = self.observe(21.8)
        self.assertEqual((result['action'], result['reason']), ('open', 'sustained_shortfall'))
        self.wait(1)
        rebound = self.observe(21.9)
        self.assertEqual((rebound['action'], rebound['reason']), ('wait', 'room_recovering'))
        self.assertEqual(rebound['deficit_degree_minutes'], 0)

    def test_same_217_rising_and_cooling_have_different_requests(self):
        self.observe(21.8)
        self.wait(45)
        self.assertEqual(self.observe(21.7)['action'], 'open')
        self.wait(40)
        self.observe(21.6)
        self.wait(30)
        self.assertEqual(self.observe(21.7)['reason'], 'room_recovering')

    def test_invalid_clock_gap_target_change_and_valve_phase_do_not_bridge_trend(self):
        for reset in ('valid', 'enabled', 'gap', 'target', 'valve_on'):
            with self.subTest(reset=reset):
                self.setUp()
                self.evaluate()
                self.wait(35)
                if reset in ('valid','enabled'):
                    self.evaluate(**{reset: False})
                    self.evaluate(**{reset: True})
                elif reset == 'gap':
                    self.now += 600
                    self.evaluate()
                elif reset == 'target':
                    self.evaluate(target=22.5)
                    self.evaluate(target=22.0)
                else:
                    self.evaluate(valve_on=True)
                    self.evaluate(valve_on=False)
                self.now += 60
                self.assertIsNone(self.observe(21.8)['trough_if_wait'])

    def test_open_estimates_with_delivery_separate_warming_from_storage(self):
        phase = {'lag_minutes': 60, 'source': 'warming_fit', 'rate_c_per_hour': 0.42,
                 'heating_confirmed': True, 'delivered_heat_c': 0.22, 'charge_minutes': 30}
        result = self.evaluate(valve_on=True, phase=phase)
        self.assertAlmostEqual(result['peak_close_now'], 22.12)
        self.assertGreater(result['peak_if_continue'], 22.3)
        self.assertEqual(result['reason'], 'peak_if_continue')
        self.assertIsNone(result['trough_if_wait'])
        # Delivery has paused: current residual still exists, continuing power cannot be forecast.
        result = self.evaluate(phase={**phase, 'heating_confirmed': False})
        self.assertIsNone(result['peak_if_continue'])
        self.assertEqual(result['reason'], 'coast_to_target')

    def test_open_edge_and_missing_heat_do_not_invent_a_peak(self):
        phase = {'lag_minutes': 60, 'source': 'observed', 'temperature': 21.9,
                 'heating_confirmed': False, 'delivered_heat_c': 0}
        result = self.evaluate(valve_on=True, phase=phase)
        self.assertEqual(result['action'], 'hold')
        self.assertIsNone(result['peak_close_now'])
        self.assertIsNone(result['peak_if_continue'])
        self.assertEqual(self.observe(22.0)['reason'], 'measured_target')

    def test_disabled_unknown_stale_future_or_mismatched_are_unavailable(self):
        for change in ({'enabled':False}, {'valid':False}, {'valve_on':None},
                       {'changed':self.now+5}, {'half_band':0}, {'max_report_age':0},
                       {'temperature':float('nan')},
                       {'phase':{'phase':'on','lag_minutes':60}},
                       {'phase':{'target':21,'lag_minutes':60}}):
            with self.subTest(change=change):
                self.setUp()
                self.assertEqual(self.evaluate(**change)['action'], 'unavailable')
        self.setUp()
        self.evaluate()
        # Past 90 min, trend is suppressed (wait), and past 240 min report becomes stale_room_report.
        self.assertEqual(self.wait(91)['reason'], 'awaiting_room_evidence')
        self.assertEqual(self.wait(150)['reason'], 'stale_room_report')

    def test_mid_heating_flat_plateau_beyond_90m_keeps_holding_until_240m(self):
        phase = {'lag_minutes': 60, 'source': 'delivery_estimate', 'temperature': 21.85,
                 'heating_confirmed': True, 'delivered_heat_c': 0.15, 'charge_minutes': 30}
        self.inputs.update(temperature=21.7, valve_on=True, residual_cap=0.15, phase=phase)
        self.assertEqual(self.evaluate()['action'], 'hold')
        # Still holding at 95 min and 200 min without a 0.1°C tick (slow cold-day heating).
        self.assertEqual(self.wait(95)['action'], 'hold')
        self.assertEqual(self.wait(105)['action'], 'hold')
        # Past 240 min safety limit, withdraw demand.
        stale = self.wait(41)
        self.assertEqual((stale['action'], stale['reason']), ('unavailable', 'stale_room_report'))

    def test_closed_valve_beyond_90m_blocks_trend_extrapolation_but_protects_lower_bound(self):
        self.observe(22.0)
        self.wait(30)
        self.observe(21.8)
        self.assertEqual((self.evaluate()['action'], self.evaluate()['reason']), ('open', 'trough_if_wait'))
        # After 91 min flat at 21.8°C (> lower 21.7°C), stale cooling slope must NOT open valve.
        flat = self.wait(91)
        self.assertEqual((flat['action'], flat['reason']), ('wait', 'awaiting_room_evidence'))
        self.assertIsNone(flat['trough_if_wait'])
        self.assertEqual(flat['deficit_degree_minutes'], 0.0)
        # If flat at lower bound (21.7°C) within 240 min, lower-bound protection still opens.
        self.setUp()
        self.observe(21.7)
        cold_flat = self.wait(95)
        self.assertEqual((cold_flat['action'], cold_flat['reason']), ('open', 'measured_lower_bound'))
        # Past 240 min, even lower bound withdraws as stale_room_report.
        expired = self.wait(146)
        self.assertEqual((expired['action'], expired['reason']), ('unavailable', 'stale_room_report'))


if __name__ == '__main__':
    unittest.main()
