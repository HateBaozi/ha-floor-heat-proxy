"""Regression checks for in-cycle, measured warming with irregular source updates."""
import importlib.util
from pathlib import Path
import unittest


PATH = Path(__file__).resolve().parents[1] / 'custom_components/floor_heat_proxy/warm_response.py'
SPEC = importlib.util.spec_from_file_location('floor_heat_warm_response', PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class WarmResponseTest(unittest.TestCase):
    def setUp(self):
        self.warm = module.WarmResponse()

    def step(self, minute, temp, changed, *, valve=True, heat=True, valid=True, horizon=25):
        self.warm.update(minute*60, temperature=temp, source_changed=changed*60,
                         valve_on=valve, heating_confirmed=heat, valid=valid,
                         horizon_minutes=horizon)

    def rising(self):
        for t in range(31):
            tick = (t//15)*15
            self.step(t, 21+tick/150, tick)

    def test_forecast_on_three_source_points_and_dashboard_horizon_updates(self):
        self.rising()
        self.assertEqual(self.warm.sample_count, 3)
        self.assertAlmostEqual(self.warm.rise_rate_c_per_hour, 0.4)
        self.assertAlmostEqual(self.warm.stop_temperature, 21.2+0.4*25/60)
        self.step(31,21.2,30,horizon=10)
        self.assertAlmostEqual(self.warm.stop_temperature,21.2+0.4*10/60)
        self.assertAlmostEqual(self.warm.observed_temperature,21.2)

    def test_idle_opening_and_pump_loss_do_not_supply_warming_samples(self):
        for t in range(30):
            self.step(t,20+t/10,t,valve=False)
        self.step(30,22.9,29)
        self.assertEqual(self.warm.sample_count,0)
        self.step(31,23,31)
        self.step(32,23.1,32)
        self.assertTrue(self.warm.rising_from_low)
        self.assertIsNone(self.warm.stop_temperature)
        self.step(33,23.2,33,heat=False)
        self.assertFalse(self.warm.rising_from_low)
        self.step(34,23.2,33)
        self.assertEqual(self.warm.sample_count,0)

    def test_republishing_same_number_never_renews_rise_or_forecast(self):
        self.rising()
        for t in range(31,93):
            self.step(t,21.2,t)
        self.assertEqual(self.warm.sample_count,3)
        self.assertIsNone(self.warm.stop_temperature)
        self.assertFalse(self.warm.rising_from_low)

    def test_fall_invalid_input_and_clock_gap_end_the_fitted_segment(self):
        self.rising()
        self.step(31,21.1,31)
        self.assertEqual(self.warm.sample_count,1)
        self.assertIsNone(self.warm.stop_temperature)
        self.step(32,21.2,32)
        self.step(33,21.3,33,valid=False)
        self.assertEqual(self.warm.sample_count,0)
        self.step(34,21.3,33)
        self.assertEqual(self.warm.sample_count,0)
        self.step(90,22.0,89)
        self.assertEqual(self.warm.sample_count,0)

    def test_short_cluster_or_single_jump_does_not_forecast(self):
        for minute in range(6):
            self.step(minute,20+minute/10,minute)
        self.assertIsNone(self.warm.stop_temperature)
        self.step(6,22.3,7)
        self.assertEqual(self.warm.sample_count,0)

    def test_forecast_limits_correction_and_inactive_states_clear_observation(self):
        for t in range(21):
            self.step(t,20+(t//10)*.5,(t//10)*10,horizon=120)
        self.assertAlmostEqual(self.warm.stop_temperature,21.35)
        self.step(21,21,20,valve=None)
        self.assertIsNone(self.warm.stop_temperature)
        self.assertIsNone(self.warm.observed_temperature)

    def test_heat_allowance_only_integrates_confirmed_time_in_this_opening(self):
        # Repeated temperature readback predates opening; no observed slope.
        for t in range(61):
            self.step(t,22.8,-15,heat=t>=10)
        self.assertIsNone(self.warm.stop_temperature)
        self.assertIsNone(self.warm.observed_temperature)
        self.assertAlmostEqual(self.warm.delivered_heat_c, .25*(1-module.exp(-50/30)))
        self.assertGreaterEqual(self.warm.delivery_stop_temperature,23)
        self.step(61,22.8,-15,valve=False)
        self.assertEqual(self.warm.delivered_heat_c,0)
        self.assertIsNone(self.warm.delivery_stop_temperature)
        self.step(62,22.8,-15)
        self.assertIsNone(self.warm.delivery_stop_temperature)

    def test_heat_allowance_decays_with_valve_open_but_pump_off(self):
        for t in range(11):
            self.step(t,21.8,-1)
        self.step(11,21.8,-1,heat=False)
        charge=self.warm.delivered_heat_c
        for t in range(12,42):
            self.step(t,21.8,-1,heat=False)
        self.assertAlmostEqual(self.warm.delivered_heat_c,charge*module.exp(-.5))
        self.assertIsNone(self.warm.stop_temperature)

    def test_outage_never_counts_as_delivery_and_cap_can_be_reduced(self):
        for t in range(31):
            self.step(t,22.8,-1)
        self.warm.update(31*60,temperature=22.8,source_changed=-60,valve_on=True,
                         heating_confirmed=True,valid=True,residual_cap=.05)
        self.assertAlmostEqual(self.warm.delivered_heat_c,.05)
        self.step(100,22.8,-1)
        self.assertEqual(self.warm.delivered_heat_c,0)
        self.assertIsNone(self.warm.delivery_stop_temperature)

    def test_short_pause_preserves_only_genuine_points_of_same_valve(self):
        for t in range(31):
            last = (t//15)*15
            self.step(t,21+last/150,last,heat=not 17<=t<=25)
        self.assertEqual(self.warm.sample_count,3)
        self.assertAlmostEqual(self.warm.rise_rate_c_per_hour,.4)
        for t in range(31,50):
            self.step(t,21.2,30,heat=False)
        self.step(50,21.2,30,heat=True)
        self.assertEqual(self.warm.sample_count,0)

    def test_onset_value_is_reference_only_and_does_not_predate_supply(self):
        for t in range(20):
            self.step(t,22.5,-85)
        self.assertIsNone(self.warm.confirmed_rise_c_per_hour)
        self.step(20,22.6,20)
        self.assertEqual(self.warm.sample_count,1)
        self.assertAlmostEqual(self.warm.confirmed_rise_c_per_hour,.3)
        self.assertIsNone(self.warm.stop_temperature)
        self.step(21,22.4,21)
        self.assertIsNone(self.warm.confirmed_rise_c_per_hour)
        self.step(22,22.4,21,valve=False)
        self.assertIsNone(self.warm.confirmed_rise_c_per_hour)
