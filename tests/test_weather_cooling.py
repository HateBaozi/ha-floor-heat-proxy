"""Weather corrections must earn their use on future, paired room observations."""

import importlib.util
from pathlib import Path
import unittest


PATH = Path(__file__).resolve().parents[1] / "custom_components/floor_heat_proxy/weather_cooling.py"
SPEC = importlib.util.spec_from_file_location("floor_heat_weather_test", PATH)
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


class WeatherCoolingTests(unittest.TestCase):
    def setUp(self):
        self.model = mod.WeatherCooling()
        self.clock = 0

    def observe(self, at, value, stamp, outdoor, eligible=True):
        self.model.update(at, temperature=value, changed=stamp, outdoor=outdoor, eligible=eligible)

    def interval(self, rate, outside, end_outside=None):
        # A fresh, independent closed-valve hour. The clock ticks every minute;
        # only the starting and ending observations originate from the room.
        start = self.clock
        for minute in range(60):
            self.observe(start + minute * 60, 22, start, outside)
        self.clock += 3600
        self.observe(self.clock, 22 + rate, self.clock, outside if end_outside is None else end_outside)
        self.observe(self.clock + 1, 22 + rate, self.clock, outside, eligible=False)
        self.clock += 2

    def learn_weather(self):
        for outside in [2, 12, 7] * 12:
            self.interval(-0.02 * (22 - outside) + 0.1, outside)

    def test_signed_baseline_includes_flat_and_warming_reports(self):
        self.interval(-0.3, None)
        self.interval(0.0, None)
        self.assertIsNone(self.model.estimate(22, None)["rate_c_per_hour"])
        self.interval(+0.3, 10)
        estimate = self.model.estimate(22, None)
        self.assertEqual(estimate["sample_count"], 3)
        self.assertAlmostEqual(estimate["baseline_rate_c_per_hour"], 0)
        self.assertFalse(estimate["weather_used"])

    def test_weather_must_beat_prior_baseline_on_matched_windows(self):
        for outside in [2, 12, 7] * 3:
            self.interval(-0.02 * (22 - outside) + 0.1, outside)
        early = self.model.estimate(22, 7)
        self.assertIsNotNone(early["weather_candidate_rate_c_per_hour"])
        self.assertFalse(early["weather_used"])
        self.learn_weather()
        cold = self.model.estimate(22, 2)
        mild = self.model.estimate(22, 12)
        self.assertTrue(cold["weather_used"] and mild["weather_used"])
        self.assertLess(cold["rate_c_per_hour"], mild["rate_c_per_hour"])
        self.assertLess(cold["weather_mae"], cold["baseline_mae"])
        self.assertGreater(cold["weather_validation_count"], 6)
        for outside in (None, float("nan"), -88, 32):
            result = self.model.estimate(22, outside)
            self.assertFalse(result["weather_used"])
            self.assertEqual(result["rate_c_per_hour"], result["baseline_rate_c_per_hour"])

    def test_grades_forecasts_made_at_start_before_seeing_result_or_later_weather(self):
        self.learn_weather()
        past = self.model.estimate(22, 7)
        self.interval(0.25, 7, end_outside=-10)
        end, actual, gap, base_error, weather_error = self.model.export_state()["samples"][-1]
        self.assertEqual(gap, 15)
        self.assertAlmostEqual(base_error, abs(0.25 - past["baseline_rate_c_per_hour"]))
        self.assertAlmostEqual(weather_error, abs(0.25 - past["weather_candidate_rate_c_per_hour"]))

    def test_expiry_and_unrelated_warmup_disable_weather(self):
        self.learn_weather()
        for outside in [2, 12, 7] * 40:
            self.interval(0.15, outside)
        self.assertFalse(self.model.estimate(22, 7)["weather_used"])
        self.assertLessEqual(self.model.estimate(22, 7)["sample_count"], 96)
        self.clock += 31 * 86400
        self.observe(self.clock, 22, self.clock, 7)
        self.assertIsNone(self.model.estimate(22, 7)["rate_c_per_hour"])

    def test_timer_and_postheat_carry_cannot_create_sample(self):
        self.observe(0, 22, 0, 5, eligible=False)
        for minute in range(1, 61):
            self.observe(minute * 60, 22, 0, 5)
        self.observe(3660, 21.8, 3660, 5)
        for minute in range(62, 130):
            self.observe(minute * 60, 21.8, 3660, 5)
        self.assertEqual(self.model.estimate(21.8, 5)["sample_count"], 0)
        self.observe(7800, 21.8, 7800, 5)
        self.assertEqual(self.model.export_state()["samples"][-1][1], 0)

    def test_ineligible_reboot_missing_ticks_and_reordered_reports_break_windows(self):
        for interruption in ("valve", "gap", "reorder", "restore"):
            with self.subTest(interruption=interruption):
                self.model = mod.WeatherCooling()
                self.observe(0, 22, 0, 6)
                for minute in range(1, 41):
                    if interruption == "gap" and 21 <= minute < 37:
                        continue
                    if minute == 18:
                        self.observe(1080, 22, 1080, 6)
                    if interruption == "restore" and minute == 20:
                        saved = self.model.export_state()
                        self.model = mod.WeatherCooling()
                        self.assertTrue(self.model.restore_state(saved, minute * 60))
                    if minute >= 18 and interruption == "reorder" and minute == 20:
                        self.observe(minute * 60, 21.8, 1050, 6)
                    else:
                        stamp = 1080 if minute >= 18 else 0
                        self.observe(minute * 60, 22, stamp, 6, eligible=not (interruption == "valve" and minute == 20))
                self.observe(2460, 21.9, 2460, 6)
                self.assertEqual(self.model.estimate(22, 6)["sample_count"], 0)

    def test_restore_validates_atomically_and_does_not_reuse_future_samples(self):
        self.learn_weather()
        saved = self.model.export_state()
        restored = mod.WeatherCooling()
        self.assertTrue(restored.restore_state(saved, self.clock))
        self.assertEqual(restored.estimate(22, 3), self.model.estimate(22, 3))
        self.assertFalse(restored.restore_state(saved, 0))
        for bad in ([0, -0.2, None, None, 0], [0, float("nan"), 5, 0, 0], [0, 0.1, 500, None, None]):
            self.assertFalse(restored.restore_state({"version": 1, "samples": [bad]}, self.clock))
        self.assertEqual(saved, restored.export_state())
        self.model.update(0, temperature=None, changed=None, outdoor=9, eligible=False)
        self.assertEqual(self.model.estimate(22, 7)["sample_count"], 0)
