"""Tests for the shared, strictly chronological valve-response estimator."""

from copy import deepcopy
from pathlib import Path
import importlib.util
import sys
import unittest

MODULE = Path(__file__).resolve().parents[1] / "custom_components/floor_heat_proxy/response_lag.py"
SPEC = importlib.util.spec_from_file_location("floor_heat_response_lag", MODULE)
module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = module
SPEC.loader.exec_module(module)
RoomResponseLag = module.RoomResponseLag


class Cycle:
    def __init__(self, temperatures, *, open_at=65, close_at=180,
                 heat_from=68, heat_until=180, invalid=(), target_changes=(), missing=()):
        self.temperatures = dict(temperatures)
        self.open_at, self.close_at = open_at, close_at
        self.heat_from, self.heat_until = heat_from, heat_until
        self.invalid, self.target_changes, self.missing = invalid, dict(target_changes), missing

    def run(self, model, end, after=0):
        events = []
        temp, changed, target = None, None, 21.5
        for minute in range(end+1):
            if minute in self.temperatures:
                temp = self.temperatures[minute]
                changed = minute*60
            if minute in self.target_changes:
                target = self.target_changes[minute]
            if minute < after or minute in self.missing:
                continue
            sample = model.observe(minute*60, temperature=temp, reported_at=changed,
                                   valve=self.open_at <= minute < self.close_at,
                                   heating=self.heat_from <= minute < self.heat_until,
                                   target=target, valid=minute not in self.invalid, outdoor=-3.5)
            if sample is not None:
                events.append(sample)
        return events


class ResponseLagTests(unittest.TestCase):
    initial = ((0, 21.8), (40, 21.7), (60, 21.6))

    def test_interval_brackets_trough_before_first_sustained_rise(self):
        learner = RoomResponseLag(60)
        curve = Cycle([*self.initial, (75, 21.5), (95, 21.4), (125, 21.5)])
        self.assertEqual(curve.run(learner, 144), [])
        self.assertEqual(learner.count(144*60), 0)
        [sample] = curve.run(learner, 160, after=145)
        self.assertEqual(sample, {"opened_at":65*60, "confirmed_at":145*60,
                                 "lower_minutes":30, "upper_minutes":60, "lag_minutes":45,
                                 "outdoor":-3.5})
        self.assertEqual(learner.count(160*60), 1)

    def test_no_post_open_drop_gives_zero_lower_bound_not_exact_zero_lag(self):
        [sample] = Cycle([*self.initial, (95, 21.7), (102, 21.8)]).run(RoomResponseLag(60), 130)
        self.assertEqual(sample["confirmed_at"], 102*60)
        self.assertEqual((sample["lower_minutes"],sample["upper_minutes"],sample["lag_minutes"]),
                         (0,30,15))

    def test_transient_bounce_retested_low_resets_interval(self):
        [sample] = Cycle([*self.initial, (70, 21.5), (80, 21.6), (88, 21.5),
                          (110,21.6)]).run(RoomResponseLag(60), 160)
        self.assertEqual(sample["confirmed_at"], 130*60)
        self.assertEqual(sample["lower_minutes"], 23)
        self.assertEqual(sample["upper_minutes"], 45)

    def test_post_close_check_only_confirms_a_rise_seen_before_close(self):
        curve=[*self.initial, (75,21.5),(95,21.6)]
        [event] = Cycle(curve, close_at=100).run(RoomResponseLag(60), 130)
        self.assertEqual(event["confirmed_at"],115*60)
        self.assertFalse(Cycle(curve,close_at=93).run(RoomResponseLag(60),130))
        self.assertFalse(Cycle([*curve,(101,21.5),(106,21.6)],close_at=100)
                         .run(RoomResponseLag(60),140))

    def recently_closed(self, close_delay=0.1):
        learner = RoomResponseLag(60)
        rise = 95 * 60
        curve = Cycle([*self.initial, (75, 21.5), (95, 21.6)])
        self.assertEqual(curve.run(learner, 95), [])

        def observe(at, temperature=21.6, reported_at=rise, *, target=21.5, valid=True):
            return learner.observe(at, temperature=temperature, reported_at=reported_at,
                                   valve=False, heating=False, target=target, valid=valid)

        self.assertIsNone(observe(rise + close_delay))
        return learner, rise, observe

    def test_next_valid_tick_after_close_deadline_confirms_preclose_rise_once(self):
        learner, rise, observe = self.recently_closed()
        for minute in range(1, 20):
            self.assertIsNone(observe(rise + minute * 60))
        tick = rise + 20 * 60 + 37
        sample = observe(tick)
        self.assertEqual(sample["confirmed_at"], tick)
        self.assertEqual((sample["lower_minutes"], sample["upper_minutes"]), (10, 30))
        self.assertIsNone(observe(tick))
        self.assertEqual(learner.count(tick), 1)

    def test_pending_postclose_confirmation_still_requires_valid_uninterrupted_evidence(self):
        for event in ("long_gap", "renewed_dip", "target_change", "invalid", "tied_close"):
            with self.subTest(event=event):
                learner, rise, observe = self.recently_closed(0 if event == "tied_close" else 0.1)
                last_minute = 15 if event == "long_gap" else 19
                for minute in range(1, last_minute + 1):
                    self.assertIsNone(observe(rise + minute * 60))
                tick = rise + 20 * 60 + 37
                changed = {"temperature": 21.5, "reported_at": tick} if event == "renewed_dip" else {}
                self.assertIsNone(observe(tick, target=22 if event == "target_change" else 21.5,
                                          valid=event != "invalid", **changed))
                self.assertIsNone(observe(tick + 60))
                self.assertEqual(learner.count(tick + 60), 0)

    def test_second_rise_after_closure_waits_for_full_confirmation_period(self):
        _, rise, observe = self.recently_closed()
        second_rise = rise + 2 * 60
        for minute in range(2, 20):
            self.assertIsNone(observe(rise + minute * 60, 21.7, second_rise))
        sample = observe(rise + 20 * 60, 21.7, second_rise)
        self.assertEqual(sample["upper_minutes"], 30)

    def test_reject_unknown_gaps_changing_target_missing_heat_and_short_rest(self):
        curve = [*self.initial, (95,21.7),(105,21.8)]
        for args in ({"invalid":[80]}, {"missing":range(78,88)}, {"target_changes":[(80,22)]},
                     {"target_changes":[(54,22)]}, {"heat_from":93}, {"open_at":55},
                     {"heat_from":120}):
            with self.subTest(args=args):
                self.assertEqual(Cycle(curve, **args).run(RoomResponseLag(60),140), [])
        self.assertEqual(Cycle([(0,21.6),(95,21.7),(105,21.8)]).run(RoomResponseLag(60),140), [])
        self.assertEqual(Cycle([*self.initial,(64,21.7),(95,21.8),(105,21.9)])
                         .run(RoomResponseLag(60),140), [])

    def test_held_temperature_no_heat_no_trough_and_unbounded_read_intervals(self):
        self.assertEqual(Cycle(self.initial).run(RoomResponseLag(60), 230), [])
        curve = [*self.initial, (315,21.7)]
        self.assertEqual(Cycle(curve,close_at=420).run(RoomResponseLag(60),350), [])

    def test_new_cycle_cannot_inherit_a_dip_from_the_previous_open_valve(self):
        first = Cycle([(0, 21.8), (35, 21.7)], open_at=0, close_at=40, heat_from=5)
        second = Cycle([(0, 21.8), (35, 21.7), (125, 21.8), (132, 21.9)],
                       open_at=101, close_at=180, heat_from=105)
        learner = RoomResponseLag(60)
        self.assertFalse(first.run(learner, 40))
        self.assertFalse(second.run(learner, 160, after=41))

    def test_opening_edge_alone_cannot_supply_preceding_fall(self):
        readings = [(0, 21.8), (65, 21.7), (100, 21.8), (120, 21.9)]
        self.assertFalse(Cycle(readings).run(RoomResponseLag(60), 130))
        readings.insert(1, (60, 21.75))
        [sample] = Cycle(readings).run(RoomResponseLag(60), 130)
        self.assertEqual(sample["opened_at"], 65*60)

    def test_restore_only_completed_samples_and_ignore_invalid_records_atomically(self):
        learner=RoomResponseLag(70)
        curve=Cycle([*self.initial,(95,21.7),(105,21.8)])
        self.assertEqual(curve.run(learner,100), [])
        restarted=RoomResponseLag(70)
        self.assertTrue(restarted.restore_state(learner.export_state(),100*60))
        self.assertEqual(curve.run(restarted,180,after=101), [])
        events=curve.run(learner,170,after=101)
        self.assertEqual(len(events),1)
        saved=learner.export_state()
        self.assertTrue(restarted.restore_state(saved,180*60))
        self.assertEqual(restarted.count(180*60),1)
        for k,v in (("lag_minutes",222),("confirmed_at",200*60),("lower_minutes",-1),("outdoor",False)):
            corrupt=deepcopy(saved)
            corrupt["samples"][0][k]=v
            self.assertFalse(restarted.restore_state(corrupt,180*60))
            self.assertEqual(restarted.export_state(),saved)
        self.assertTrue(restarted.restore_state(saved,35*86400))
        self.assertEqual(restarted.count(35*86400),0)

    def test_estimates_use_only_recent_completed_episodes_and_seed_in_sparse_history(self):
        learner=RoomResponseLag(75)
        records=[]
        for i,lag in enumerate((30,60,90,120,150)):
            t=i*86400
            records.append({"opened_at":t,"confirmed_at":t+3*3600,"lower_minutes":lag-10,
                            "upper_minutes":lag+10,"lag_minutes":lag,"outdoor":None})
        self.assertTrue(learner.restore_state({"version":1,"samples":records},5*86400))
        self.assertEqual(learner.minutes(3600),75)
        self.assertEqual(learner.minutes(4*3600),75)
        self.assertEqual(learner.minutes(86400+4*3600),60)
        self.assertEqual(learner.minutes(5*86400),90)
        self.assertEqual(learner.minutes(36*86400),75)
        disabled=RoomResponseLag(0)
        self.assertTrue(disabled.restore_state(learner.export_state(),5*86400))
        self.assertEqual(disabled.minutes(5*86400),0)
        for bad_seed in (True, -1, float("inf"),241):
            with self.assertRaises(ValueError):
                RoomResponseLag(bad_seed)


if __name__ == "__main__":
    unittest.main()
