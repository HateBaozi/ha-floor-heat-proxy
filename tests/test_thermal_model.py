"""Numerical/temporal regression tests, independent of Home Assistant or hardware."""

from copy import deepcopy
import importlib.util
import json
import math
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[1] / "custom_components/floor_heat_proxy/thermal_model.py"
SPEC = importlib.util.spec_from_file_location("floor_heat_thermal_model", MODULE)
thermal_model = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(thermal_model)
ThermalModel = thermal_model.ThermalModel
EPOCH = 1_792_555_200.0


class ThermalModelTests(unittest.TestCase):
    def series(self, model, count, *, start=0, step=60, slope=0.01, heating=False, cap=0.25):
        result = None
        for index in range(count):
            time = start + step * index
            result = model.update(EPOCH + time, 20 + slope * time / 60, heating, residual_cap=cap)
        return result

    def charged(self):
        model = ThermalModel()
        self.series(model, 31, slope=0, heating=True)
        return model

    def test_first_measurement_is_valid_without_an_invented_trend(self):
        result = ThermalModel().update(EPOCH, 20, False)
        self.assertTrue(result["input_valid"])
        self.assertEqual(result["quality"], "warming_up")
        self.assertIsNone(result["slope_10m"])
        self.assertIsNone(result["slope_30m"])
        self.assertIsNone(result["trend_slope"])
        self.assertEqual(result["predicted_temperature"], 20)

    def test_short_window_needs_six_points_and_five_minutes(self):
        model = ThermalModel()
        self.assertIsNone(self.series(model, 5)["slope_10m"])
        result = model.update(EPOCH + 300, 20.05, False)
        self.assertAlmostEqual(result["slope_10m"], 0.01)
        self.assertEqual(result["quality"], "ready")
        self.assertIsNone(result["slope_30m"])

    def test_long_window_needs_sixteen_points_and_fifteen_minutes(self):
        model = ThermalModel()
        self.assertIsNone(self.series(model, 15)["slope_30m"])
        result = model.update(EPOCH + 900, 20.15, False)
        self.assertAlmostEqual(result["slope_30m"], 0.01)

    def test_event_burst_cannot_manufacture_samples(self):
        model = ThermalModel()
        for second in range(59):
            result = model.update(EPOCH + second, 20 + second / 6000, second % 2 == 0)
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["coverage_minutes"], 0)
        result = model.update(EPOCH + 60, 20.01, False)
        self.assertEqual(result["sample_count"], 2)
        self.assertEqual(result["coverage_minutes"], 1)

    def test_repeated_timestamp_does_not_advance_heat_or_sampling(self):
        model = ThermalModel()
        model.update(EPOCH, 20, True)
        for _ in range(100):
            result = model.update(EPOCH, 20, True)
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["residual_temperature"], 0)

    def test_ols_uses_actual_irregular_timestamps(self):
        model = ThermalModel()
        times = (0, 63, 131, 203, 291, 385, 490)
        for elapsed in times:
            result = model.update(EPOCH + elapsed, 20 + 0.02 * elapsed / 60, False)
        self.assertAlmostEqual(result["slope_10m"], 0.02, places=12)
        self.assertAlmostEqual(result["coverage_minutes"], 490 / 60)

    def test_minute_timer_jitter_does_not_drop_ready_trend_or_prediction(self):
        model = ThermalModel()
        for minute in range(41):
            elapsed = minute * 60 + (0.001 if minute % 2 else 0)
            timestamp = EPOCH + elapsed
            temperature = 20 + 0.01 * (timestamp - EPOCH) / 60
            result = model.update(timestamp, temperature, False)
            if minute >= 5:
                with self.subTest(minute=minute):
                    self.assertEqual(result["quality"], "ready")
                    self.assertAlmostEqual(result["slope_10m"], 0.01)
                    self.assertAlmostEqual(result["predicted_temperature"], temperature + 0.25)
            restored = ThermalModel()
            self.assertTrue(restored.restore_state(model.export_state(), timestamp))

    def test_one_second_sampling_tolerance_keeps_history_bounded_and_restorable(self):
        model = ThermalModel()
        for index in range(100):
            result = model.update(EPOCH + 59 * index, 20, False)
            self.assertLessEqual(result["sample_count"], 32)
            self.assertTrue(ThermalModel().restore_state(model.export_state(), EPOCH + 59 * index))
        self.assertEqual(result["sample_count"], 32)

    def test_timer_tolerance_does_not_allow_event_bursts_to_invent_samples(self):
        model = ThermalModel()
        for second in range(59):
            for _ in range(10):
                result = model.update(EPOCH + second, 20, False)
        self.assertEqual(result["sample_count"], 1)
        result = model.update(EPOCH + 58.999, 20, False)
        self.assertEqual(result["sample_count"], 1)
        result = model.update(EPOCH + 59, 20, False)
        self.assertEqual(result["sample_count"], 2)

    def test_flat_readings_are_valid_independent_samples_at_real_minutes(self):
        result = self.series(ThermalModel(), 31, slope=0)
        self.assertEqual(result["slope_10m"], 0)
        self.assertEqual(result["slope_30m"], 0)
        self.assertEqual(result["predicted_temperature"], 20)

    def test_window_is_rolling_and_does_not_reset_at_ten_minutes(self):
        model = ThermalModel()
        before = self.series(model, 10)
        at = model.update(EPOCH + 600, 20.1, False)
        after = model.update(EPOCH + 660, 20.11, False)
        for result in (before, at, after):
            self.assertAlmostEqual(result["slope_10m"], 0.01)

    def test_only_recent_thirty_one_minutes_are_retained(self):
        model = ThermalModel()
        result = self.series(model, 181, slope=0)
        self.assertEqual(result["sample_count"], 32)
        self.assertEqual(result["coverage_minutes"], 31)
        self.assertEqual(len(model.export_state()["samples"]), 32)

    def test_only_ready_short_window_is_used_at_full_weight(self):
        result = self.series(ThermalModel(), 6, slope=0.02)
        self.assertAlmostEqual(result["trend_slope"], 0.02)
        self.assertAlmostEqual(result["trend_delta"], 0.5)

    def test_ols_windows_mix_seventy_thirty_then_smooth_over_real_time(self):
        model = ThermalModel()
        self.series(model, 16, slope=0)
        previous = model.update(EPOCH + 960, 20.1, False)
        result = model.update(EPOCH + 1020, 20.2, False)
        raw = 0.7 * result["slope_10m"] + 0.3 * result["slope_30m"]
        expected = previous["trend_slope"] + (raw - previous["trend_slope"]) * (1 - math.exp(-1 / 3))
        self.assertAlmostEqual(result["trend_slope"], expected)

    def test_smoothing_uses_actual_seconds_not_call_count(self):
        model = ThermalModel()
        self.series(model, 6, slope=0)
        first = model.update(EPOCH + 360, 20.3, False)
        second = model.update(EPOCH + 390, 20.3, False)
        raw = first["slope_10m"]
        expected = first["trend_slope"] + (raw - first["trend_slope"]) * (1 - math.exp(-0.5 / 3))
        self.assertAlmostEqual(second["trend_slope"], expected)
        self.assertEqual(second["sample_count"], first["sample_count"])

    def test_zero_smoothing_uses_the_current_blended_trend(self):
        model = ThermalModel(trend_smoothing_minutes=0)
        self.series(model, 16, slope=0)
        result = model.update(EPOCH + 960, 20.1, False)
        expected = 0.7 * result["slope_10m"] + 0.3 * result["slope_30m"]
        self.assertAlmostEqual(result["trend_slope"], expected)

    def test_positive_and_negative_slopes_are_bounded(self):
        for direction in (-1, 1):
            with self.subTest(direction=direction):
                result = self.series(ThermalModel(), 6, slope=direction * 0.1)
                self.assertAlmostEqual(result["slope_10m"], direction * 0.1)
                self.assertAlmostEqual(result["trend_slope"], direction * 0.05)
                self.assertAlmostEqual(result["predicted_temperature"] - (20 + direction * 0.5), direction)

    def test_user_defined_prediction_correction_bound(self):
        result = self.series(ThermalModel(max_correction=0.2), 6, slope=0.04)
        self.assertAlmostEqual(result["predicted_temperature"], 20.4)

    def test_rising_trend_does_not_double_count_residual(self):
        result = self.series(ThermalModel(), 31, slope=0.01, heating=True)
        self.assertAlmostEqual(result["trend_delta"], 0.25)
        self.assertGreater(result["residual_temperature"], 0.1)
        self.assertAlmostEqual(result["predicted_temperature"], 20.55)

    def test_residual_larger_than_rising_trend_supplies_only_difference(self):
        result = self.series(ThermalModel(), 31, slope=0.001, heating=True)
        self.assertAlmostEqual(result["predicted_temperature"], 20.03 + result["residual_temperature"])

    def test_falling_trend_and_residual_combine(self):
        result = self.series(ThermalModel(), 31, slope=-0.001, heating=True)
        self.assertAlmostEqual(result["predicted_temperature"], 19.97 - 0.025 + result["residual_temperature"])

    def test_turning_heat_on_does_not_retroactively_charge(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        result = model.update(EPOCH + 60, 20, True)
        self.assertEqual(result["residual_temperature"], 0)
        result = model.update(EPOCH + 120, 20, True)
        self.assertAlmostEqual(result["residual_temperature"], 0.25 * (1 - math.exp(-1 / 30)))

    def test_turning_heat_off_integrates_previous_heating_interval(self):
        model = ThermalModel()
        model.update(EPOCH, 20, True)
        off = model.update(EPOCH + 60, 20, False)
        self.assertAlmostEqual(off["residual_temperature"], 0.25 * (1 - math.exp(-1 / 30)))
        later = model.update(EPOCH + 120, 20, False)
        self.assertAlmostEqual(later["residual_temperature"], off["residual_temperature"] * math.exp(-1 / 60))

    def test_heating_charge_matches_analytic_solution(self):
        result = self.series(ThermalModel(), 31, slope=0, heating=True)
        self.assertAlmostEqual(result["residual_temperature"], 0.25 * (1 - math.exp(-1)))

    def test_decay_matches_analytic_solution_across_minutes(self):
        model = self.charged()
        initial = model.update(EPOCH + 1800, 20, False)["residual_temperature"]
        for minute in range(31, 91):
            result = model.update(EPOCH + minute * 60, 20, False)
        self.assertAlmostEqual(result["residual_temperature"], initial / math.e)

    def test_heat_events_between_temperature_samples_are_integrated(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        model.update(EPOCH + 10, 20, True)
        model.update(EPOCH + 40, 20, False)
        result = model.update(EPOCH + 60, 20, False)
        expected = 0.25 * (1 - math.exp(-30 / 1800)) * math.exp(-20 / 3600)
        self.assertAlmostEqual(result["residual_temperature"], expected)
        self.assertEqual(result["sample_count"], 2)

    def test_downward_cap_change_is_immediate(self):
        model = self.charged()
        result = model.update(EPOCH + 1800, 20, True, residual_cap=0.05)
        self.assertEqual(result["residual_temperature"], 0.05)

    def test_upward_cap_change_does_not_instantly_invent_heat(self):
        model = self.charged()
        original = model.export_state()["residual"]
        result = model.update(EPOCH + 1800, 20, True, residual_cap=0.5)
        self.assertEqual(result["residual_temperature"], original)

    def test_zero_cap_removes_existing_residual(self):
        model = self.charged()
        result = model.update(EPOCH + 1860, 20, True, residual_cap=0)
        self.assertEqual(result["residual_temperature"], 0)

    def test_heating_requires_confirmed_boolean(self):
        for heating in (False, None, "on", "off", 1):
            with self.subTest(heating=heating):
                result = self.series(ThermalModel(), 6, heating=heating)
                self.assertEqual(result["residual_temperature"], 0)
                self.assertFalse(result["heating_confirmed"])

    def test_invalid_temperature_clears_history_and_decays_not_charges(self):
        for value in (None, float("nan"), float("inf"), -float("inf"), -10.01, 50.01, "unknown", True):
            with self.subTest(value=value):
                model = self.charged()
                original = model.export_state()["residual"]
                result = model.update(EPOCH + 1860, value, True)
                self.assertFalse(result["input_valid"])
                self.assertEqual(result["quality"], "invalid")
                self.assertIsNone(result["predicted_temperature"])
                self.assertFalse(result["heating_confirmed"])
                self.assertEqual(result["sample_count"], 0)
                self.assertAlmostEqual(result["residual_temperature"], original * math.exp(-1 / 60))
                json.dumps(model.export_state(), allow_nan=False)

    def test_valid_temperature_boundaries_and_numeric_strings(self):
        for value in (-10, 50, "20.5"):
            self.assertTrue(ThermalModel().update(EPOCH, value, False)["input_valid"])

    def test_invalid_source_even_with_valid_temperature_is_unavailable(self):
        model = self.charged()
        result = model.update(EPOCH + 1860, 20, True, source_valid=False)
        self.assertFalse(result["input_valid"])
        self.assertIsNone(result["predicted_temperature"])
        self.assertEqual(result["sample_count"], 0)

    def test_valid_reading_after_invalid_source_starts_fresh_without_gap_charge(self):
        model = self.charged()
        invalid = model.update(EPOCH + 1860, None, True)
        result = model.update(EPOCH + 1920, 20, True)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["sample_count"], 1)
        self.assertAlmostEqual(result["residual_temperature"], invalid["residual_temperature"] * math.exp(-1 / 60))

    def test_invalid_timestamp_is_unavailable_and_does_not_poison_json(self):
        for timestamp in (None, float("nan"), float("inf"), True, "unknown"):
            model = self.charged()
            result = model.update(timestamp, 20, True)
            self.assertEqual(result["quality"], "invalid")
            self.assertIsNone(result["predicted_temperature"])
            json.dumps(model.export_state(), allow_nan=False)

    def test_gap_over_five_minutes_clears_trend_and_only_decays_heat(self):
        model = self.charged()
        original = model.export_state()["residual"]
        result = model.update(EPOCH + 2101, 20, True)
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["quality"], "warming_up")
        self.assertAlmostEqual(result["residual_temperature"], original * math.exp(-301 / 3600))

    def test_exact_five_minute_gap_is_allowed(self):
        model = self.charged()
        result = model.update(EPOCH + 2100, 20, True)
        self.assertGreater(result["sample_count"], 1)
        self.assertEqual(result["quality"], "ready")
        self.assertAlmostEqual(result["residual_temperature"], 0.25 * (1 - math.exp(-35 / 30)))

    def test_clock_rollback_discards_trend_without_adding_heat(self):
        model = self.charged()
        original = model.export_state()["residual"]
        result = model.update(EPOCH + 1700, 20, True)
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["residual_temperature"], original)

    def test_spike_is_unavailable_and_does_not_enter_samples(self):
        model = ThermalModel()
        self.series(model, 6, slope=0)
        before = model.export_state()["samples"]
        result = model.update(EPOCH + 360, 22, False)
        self.assertEqual(result["quality"], "settling")
        self.assertIsNone(result["predicted_temperature"])
        self.assertEqual(result["sample_count"], len(before))
        result = model.update(EPOCH + 420, 20, False)
        self.assertTrue(result["input_valid"])
        self.assertAlmostEqual(result["slope_10m"], 0)

    def test_pending_spike_cannot_continue_charging(self):
        model = self.charged()
        original = model.export_state()["residual"]
        result = model.update(EPOCH + 1860, 22, True)
        self.assertEqual(result["quality"], "settling")
        self.assertAlmostEqual(result["residual_temperature"], original * math.exp(-1 / 60))

    def test_long_quarantine_return_to_old_level_does_not_bridge_missing_history(self):
        model = ThermalModel()
        self.series(model, 31)
        for minute in range(31, 41):
            result = model.update(EPOCH + minute * 60, 22 if minute % 2 else 23, False)
            self.assertEqual(result["quality"], "settling")
        result = model.update(EPOCH + 41 * 60, 20.3, False)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["sample_count"], 1)
        self.assertIsNone(result["slope_10m"])
        self.assertIsNone(result["slope_30m"])
        self.assertEqual(result["predicted_temperature"], 20.3)

    def test_every_quarantine_transition_exports_a_restorable_snapshot(self):
        model = ThermalModel()
        self.series(model, 31)
        events = [(minute * 60, 22 if minute % 2 else 23) for minute in range(31, 41)]
        events += [(41 * 60, 20.3), (42 * 60, 20.31)]
        events += [(minute * 60, 23) for minute in range(43, 46)]
        for elapsed, temperature in events:
            with self.subTest(elapsed=elapsed):
                result = model.update(EPOCH + elapsed, temperature, False)
                saved = json.loads(json.dumps(model.export_state(), allow_nan=False))
                restored = ThermalModel()
                self.assertTrue(restored.restore_state(saved, EPOCH + elapsed))
                next_result = restored.update(EPOCH + elapsed, temperature, False)
                if result["input_valid"]:
                    self.assertEqual(next_result["quality"], result["quality"])
                    self.assertEqual(next_result["predicted_temperature"], result["predicted_temperature"])

    def test_stable_new_level_requires_nominal_two_minutes_and_three_spaced_points(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        for second in range(60, 179):
            result = model.update(EPOCH + second, 22, False)
            self.assertEqual(result["quality"], "settling")
        result = model.update(EPOCH + 180, 22.1, False)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["sample_count"], 1)
        self.assertEqual(result["predicted_temperature"], 22.1)

    def test_candidate_timer_jitter_does_not_add_an_extra_minute(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        self.assertEqual(model.update(EPOCH + 60.001, 22, False)["quality"], "settling")
        self.assertEqual(model.update(EPOCH + 120, 22, False)["quality"], "settling")
        result = model.update(EPOCH + 180, 22, False)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["sample_count"], 1)

    def test_candidate_tolerance_still_requires_elapsed_time_and_spaced_samples(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        model.update(EPOCH + 60, 22, False)
        model.update(EPOCH + 119, 22, False)
        self.assertEqual(model.update(EPOCH + 178, 22, False)["quality"], "settling")
        self.assertEqual(model.update(EPOCH + 178.999, 22, False)["quality"], "settling")
        self.assertEqual(model.update(EPOCH + 179, 22, False)["quality"], "warming_up")

    def test_two_readings_two_minutes_apart_are_not_three_samples(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        model.update(EPOCH + 60, 22, False)
        self.assertEqual(model.update(EPOCH + 180, 22, False)["quality"], "settling")
        self.assertEqual(model.update(EPOCH + 240, 22, False)["quality"], "warming_up")

    def test_unstable_new_level_restarts_confirmation_time(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        model.update(EPOCH + 60, 22, False)
        model.update(EPOCH + 120, 23, False)
        self.assertEqual(model.update(EPOCH + 180, 23, False)["quality"], "settling")
        result = model.update(EPOCH + 240, 23, False)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["predicted_temperature"], 23)

    def test_stable_level_tolerance_is_relative_to_initial_candidate(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        model.update(EPOCH + 60, 22, False)
        model.update(EPOCH + 120, 22.25, False)
        self.assertEqual(model.update(EPOCH + 180, 22.5, False)["quality"], "settling")

    def test_jump_detection_uses_strict_thresholds(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        self.assertTrue(model.update(EPOCH + 60, 20.8, False)["input_valid"])
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        self.assertTrue(model.update(EPOCH + 180, 20.9, False)["input_valid"])

    def test_large_slow_temperature_change_is_not_a_spike(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        self.assertTrue(model.update(EPOCH + 300, 21, False)["input_valid"])

    def test_restart_decays_heat_without_reconstructing_heating(self):
        model = self.charged()
        saved = json.loads(json.dumps(model.export_state(), allow_nan=False))
        restored = ThermalModel()
        self.assertTrue(restored.restore_state(saved, EPOCH + 1860))
        result = restored.update(EPOCH + 1920, 20, True)
        expected = saved["residual"] * math.exp(-120 / 3600)
        self.assertAlmostEqual(result["residual_temperature"], expected)
        self.assertTrue(result["heating_confirmed"])

    def test_short_restart_preserves_recent_trend(self):
        model = ThermalModel()
        self.series(model, 31)
        saved = model.export_state()
        restored = ThermalModel()
        self.assertTrue(restored.restore_state(saved, EPOCH + 1830))
        self.assertTrue(all(t >= EPOCH + 30 for t, _ in restored.export_state()["samples"]))
        result = restored.update(EPOCH + 1860, 20.31, False)
        self.assertEqual(result["quality"], "ready")
        self.assertAlmostEqual(result["slope_10m"], 0.01)

    def test_long_restart_discards_trend_and_only_decays(self):
        model = self.charged()
        saved = model.export_state()
        restored = ThermalModel()
        self.assertTrue(restored.restore_state(saved, EPOCH + 5400))
        result = restored.update(EPOCH + 5400, 20, True)
        self.assertEqual(result["quality"], "warming_up")
        self.assertEqual(result["sample_count"], 1)
        self.assertAlmostEqual(result["residual_temperature"], saved["residual"] / math.e)

    def test_repeat_restart_snapshot_remains_restorable(self):
        model = self.charged()
        second = ThermalModel()
        self.assertTrue(second.restore_state(model.export_state(), EPOCH + 1830))
        third = ThermalModel()
        self.assertTrue(third.restore_state(second.export_state(), EPOCH + 1860))
        self.assertAlmostEqual(third.export_state()["residual"], model.export_state()["residual"] * math.exp(-1 / 60))

    def test_repeat_restarts_cannot_keep_unobserved_history_alive(self):
        model = self.charged()
        second = ThermalModel()
        self.assertTrue(second.restore_state(model.export_state(), EPOCH + 2100))
        third = ThermalModel()
        self.assertTrue(third.restore_state(second.export_state(), EPOCH + 2400))
        self.assertEqual(third.export_state()["samples"], [])
        fourth = ThermalModel()
        self.assertTrue(fourth.restore_state(third.export_state(), EPOCH + 2700))

    def test_restore_rejects_trend_without_enough_observations(self):
        model = ThermalModel()
        model.update(EPOCH, 20, False)
        saved = model.export_state()
        saved["trend"] = 0.01
        saved["trend_timestamp"] = EPOCH
        self.assertFalse(ThermalModel().restore_state(saved, EPOCH))

    def test_pending_spike_is_not_restored_as_trusted_temperature(self):
        model = self.charged()
        model.update(EPOCH + 1860, 22, True)
        saved = model.export_state()
        self.assertEqual(saved["samples"], [])
        self.assertIsNone(saved["accepted"])
        restored = ThermalModel()
        self.assertTrue(restored.restore_state(saved, EPOCH + 1920))
        self.assertEqual(restored.update(EPOCH + 1920, 22, False)["quality"], "warming_up")

    def test_restore_invalid_state_is_atomic(self):
        model = self.charged()
        original = model.export_state()
        corruptions = []
        for key, value in (("version", 2), ("last_timestamp", float("nan")),
                           ("residual", -0.1), ("residual", 1), ("cap", float("inf")),
                           ("trend", 0.1), ("trend_timestamp", None),
                           ("accepted", [EPOCH + 1800, 99]), ("samples", "bad")):
            data = deepcopy(original)
            data[key] = value
            corruptions.append(data)
        data = deepcopy(original)
        data["samples"][2][0] = data["samples"][1][0]
        corruptions.append(data)
        data = deepcopy(original)
        data["samples"][2][1] = float("nan")
        corruptions.append(data)
        corruptions += [{}, None, {**original, "unexpected": True}]
        for data in corruptions:
            with self.subTest(data=data):
                self.assertFalse(model.restore_state(data, EPOCH + 1860))
                self.assertEqual(model.export_state(), original)

    def test_restore_rejects_future_or_invalid_now(self):
        saved = self.charged().export_state()
        for now in (EPOCH, float("nan"), float("inf"), None):
            self.assertFalse(ThermalModel().restore_state(saved, now))

    def test_restore_rejects_sparse_history_with_long_gap(self):
        saved = self.charged().export_state()
        saved["samples"] = [saved["samples"][0], saved["samples"][-1]]
        self.assertFalse(ThermalModel().restore_state(saved, EPOCH + 1860))

    def test_constructor_parameter_validation(self):
        for name in ("charge_minutes", "decay_minutes", "trend_smoothing_minutes", "max_correction"):
            for value in (-1, float("nan"), float("inf"), None, True):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    ThermalModel(**{name: value})
        for name in ("charge_minutes", "decay_minutes"):
            with self.assertRaises(ValueError):
                ThermalModel(**{name: 0})

    def test_runtime_parameter_validation(self):
        for name in ("horizon_minutes", "residual_cap"):
            for value in (-1, float("nan"), float("inf"), None, True):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    ThermalModel().update(EPOCH, 20, False, **{name: value})

    def test_extreme_finite_values_cannot_overflow_exponent_or_output(self):
        model = ThermalModel(charge_minutes=1e-300, decay_minutes=1e-300,
                             trend_smoothing_minutes=1e-300)
        self.series(model, 6, slope=0.04, heating=True)
        result = model.update(EPOCH + 360, 20.24, True, horizon_minutes=1e308, residual_cap=1e308)
        self.assertAlmostEqual(result["predicted_temperature"], 21.24)
        json.dumps(result, allow_nan=False)

    def test_zero_horizon_and_zero_correction_are_supported(self):
        model = ThermalModel(max_correction=0)
        self.series(model, 6, heating=True)
        result = model.update(EPOCH + 360, 20.06, True, horizon_minutes=0)
        self.assertEqual(result["trend_delta"], 0)
        self.assertEqual(result["predicted_temperature"], 20.06)


if __name__ == "__main__":
    unittest.main()
