"""Verify valve-phase fits, demand decisions, restart, and displayed forecasts."""

from datetime import timedelta
import unittest
from unittest.mock import patch

from test_control import PACKAGE, ROOMS, World, room_key
from test_thermal_sensor import BASE_TIME, CONFIG, STORE_KEY, FakeHass, SENSOR, State


class PhaseTests(unittest.TestCase):
    def setUp(self):
        self.model = SENSOR.RoomPhaseForecast(90, 0)
        self.temp = self.target = 21.5
        self.valve = self.heating = False
        self.now = self.changed = 10000

    def observe(self, *, valid=True, coasting=False):
        return self.model.update(self.now, temperature=self.temp, changed=self.changed,
                                 valve_on=self.valve, heating=self.heating, target=self.target,
                                 valid=valid, enabled=True, coasting=coasting, horizon_minutes=25)

    def wait(self, minutes, **kwargs):
        for _ in range(minutes):
            self.now += 60
            result = self.observe(**kwargs)
        return result

    def measure(self, value):
        self.temp = value
        self.changed = self.now
        return self.observe()

    def cooling(self):
        self.measure(22.0)
        self.wait(30)
        self.measure(21.9)
        self.wait(30)
        return self.measure(21.7)

    def test_closed_forecast_reduces_rate_as_temperature_is_held(self):
        first = self.cooling()
        self.assertEqual(first["source"], "cooling_fit")
        self.assertLess(first["temperature"], self.target)
        self.assertFalse(first["preheat"])
        later = self.wait(20)
        self.assertTrue(later["preheat"])
        self.assertGreater(later["temperature"], first["temperature"])
        self.assertFalse(self.observe(coasting=True)["preheat"])
        self.assertFalse(self.wait(71)["preheat"])

    def test_exact_touch_and_lower_target_do_not_preheat(self):
        self.cooling()
        now = self.wait(20)
        self.target = now["temperature"]
        self.assertFalse(self.observe()["preheat"])
        self.target -= 0.1
        self.assertFalse(self.observe()["preheat"])

    def test_early_open_above_target_holds_until_real_open_phase_rebound(self):
        self.cooling()
        self.assertTrue(self.wait(20)["preheat"])
        self.valve = True
        opened = self.observe()
        self.assertTrue(opened["holding"])
        self.assertFalse(opened["preheat"])
        self.assertEqual(opened["source"], "observed")
        self.assertTrue(self.wait(21)["holding"])
        self.assertTrue(self.measure(21.6)["holding"])
        self.wait(10)
        self.assertFalse(self.measure(21.7)["holding"])
        self.valve = False
        self.assertEqual(self.observe()["source"], "observed")

    def test_all_above_target_holds_are_bounded_and_cancel_on_changed_goal(self):
        for change in ("timeout", "target", "invalid", "simultaneous_rebound"):
            with self.subTest(change=change):
                self.setUp()
                self.cooling()
                self.assertTrue(self.wait(20)["preheat"])
                self.valve = True
                if change == "simultaneous_rebound":
                    self.temp += 0.1
                    self.changed = self.now
                    self.assertFalse(self.observe()["holding"])
                    continue
                self.assertTrue(self.observe()["holding"])
                if change == "timeout":
                    self.assertFalse(self.wait(106)["holding"])
                elif change == "target":
                    self.target -= 0.5
                    self.assertFalse(self.observe()["holding"])
                else:
                    self.assertFalse(self.observe(valid=False)["holding"])
                    self.assertFalse(self.observe()["holding"])

    def test_raising_target_on_the_open_edge_preserves_admission_and_later_reduction_cancels(self):
        self.cooling()
        self.assertTrue(self.wait(20)["preheat"])
        self.valve = True
        self.target = 21.6
        result = self.observe()
        self.assertTrue(result["holding"])
        self.assertEqual(result["previous_target"], 21.5)
        self.assertEqual(result["target_changed_at"], self.now)
        self.target = 21.8
        self.assertTrue(self.observe()["holding"])
        self.target = 21.55
        self.assertFalse(self.observe()["holding"])

    def test_only_master_can_stop_on_a_delivered_heat_estimate_below_target(self):
        for key, advance, expected in (("zhu_wo", 0.1, "off"), ("er_tong_fang", 0, "on")):
            with self.subTest(room=key):
                self.setUp()
                self.target = 22.0
                self.model = SENSOR.RoomPhaseForecast(50, 0, warm_stop_advance=advance)
                self.measure(21.6)
                self.valve = self.heating = True
                self.observe()
                self.wait(50)
                phase = self.measure(21.7)
                self.assertEqual(phase["source"], "delivery_estimate")
                self.assertGreaterEqual(phase["temperature"], 21.9)
                self.assertLess(phase["temperature"], 22)
                self.assertEqual(phase["advance_stop"], bool(advance))
                room = next(r for r in ROOMS if room_key(r) == key)
                world = World()
                world.set(room["temperature_sensor"], self.temp)
                world.set(room["valve_switch_entity"], "on", age=3000)
                world.set("sensor.floor_heat_"+key+"_model", phase["temperature"],
                          attributes={"input_valid": True, "phase_forecast": phase})
                world.update_template(room["predicted_temperature_entity"])
                self.assertEqual(world.update_template(room["heat_demand_entity"], previous="on"), expected)

    def test_long_lead_above_target_also_requires_recent_real_drop(self):
        self.model = SENSOR.RoomPhaseForecast(240, 0)
        self.cooling()
        self.assertTrue(self.wait(20)["preheat"])
        self.valve = True
        self.assertTrue(self.observe()["holding"])
        self.assertTrue(self.wait(80)["holding"])
        self.measure(21.7)  # same value, even with a fresh timestamp
        self.assertFalse(self.wait(10)["holding"])

        self.setUp()
        self.model = SENSOR.RoomPhaseForecast(240, 0)
        self.cooling()
        self.assertTrue(self.wait(20)["preheat"])
        self.valve = True
        self.observe()
        self.wait(80)
        self.assertTrue(self.measure(21.6)["holding"])
        self.assertTrue(self.wait(20)["holding"])
        self.assertFalse(self.wait(70)["holding"])

    def test_open_only_fit_and_no_cross_phase_restart_or_gap(self):
        self.cooling()
        self.valve = self.heating = True
        self.observe()
        self.wait(5)
        self.measure(21.6)
        self.wait(10)
        self.measure(21.7)
        self.wait(10)
        warmed = self.measure(21.8)
        self.assertEqual(warmed["source"], "warming_fit")
        self.assertGreater(warmed["temperature"], 21.8)
        self.valve = self.heating = False
        self.assertEqual(self.observe()["source"], "observed")
        self.wait(30)
        self.assertEqual(self.measure(21.7)["source"], "observed")
        self.wait(20)
        self.assertEqual(self.measure(21.6)["source"], "cooling_fit")
        self.now += 6 * 60
        self.assertEqual(self.observe()["source"], "observed")


class PhaseDemandTests(unittest.TestCase):
    def test_eight_rooms_hold_through_open_then_honor_rebound_and_targets(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                demand, temp, goal, valve = (room[key] for key in ("heat_demand_entity", "temperature_sensor",
                                                                   "target_temperature_entity", "valve_switch_entity"))
                model = "sensor.floor_heat_"+room_key(room)+"_model"
                world.set(temp, 21.7)
                world.set(goal, 21.5)
                phase = dict(phase="off", observed=21.7, target=21.5, source="cooling_fit",
                             temperature=21.46, preheat=True, holding=False, rising=False, rate_c_per_hour=-0.2)
                def set_phase(**changes):
                    phase.update(changes)
                    world.set(model, phase["temperature"], attributes={"phase_forecast":phase, "input_valid":True})
                    world.update_template(room["predicted_temperature_entity"])
                    return world.update_template(demand)
                self.assertEqual(set_phase(), "on")
                world.set(valve, "on")
                self.assertEqual(world.update_template(demand), "on")  # feedback can precede model event
                self.assertEqual(set_phase(phase="on", source="observed", temperature=21.7,
                                           holding=True, preheat=False), "on")
                self.assertEqual(set_phase(holding=False), "off")
                self.assertEqual(set_phase(holding=True), "off")  # a retained valve cannot rearm itself
                world.set(valve, "off")
                self.assertEqual(set_phase(phase="off", preheat=True), "on")
                world.set(goal, 21.0)
                self.assertEqual(world.update_template(demand), "off")
                world.set(room["enabled_entity"], "off")
                self.assertEqual(set_phase(target=21.0), "off")

    def test_deep_deficit_and_open_only_projection(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                demand = room["heat_demand_entity"]
                model = "sensor.floor_heat_"+room_key(room)+"_model"
                phase = dict(phase="off", observed=21.6, target=22.0, source="observed",
                             temperature=21.6, preheat=False, holding=False, rising=False, rate_c_per_hour=None)
                def result():
                    world.set(model, phase["temperature"], attributes={"phase_forecast":phase,"input_valid":True})
                    world.update_template(room["predicted_temperature_entity"])
                    return world.update_template(demand)
                self.assertEqual(result(), "on")
                world.set(room["valve_switch_entity"], "on", age=1300)
                phase.update(phase="on",source="warming_fit",temperature=22.1,rate_c_per_hour=0.3)
                self.assertEqual(result(), "off")
                self.assertEqual(result(), "off")


class SensorPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_phase_forecast_drives_published_value_and_lag_store_roundtrip(self):
        hass = FakeHass()
        cfg = dict(CONFIG, response_lag_minutes=60, target_temperature_entity="input_number.target")
        hass.states["input_number.target"] = State("21.5")
        now = BASE_TIME
        with patch.object(SENSOR.dt_util, "utcnow", lambda: now):
            entity = SENSOR.FloorHeatThermalSensor(hass, cfg)
            await entity.async_added_to_hass()
            for idx in range(71):
                now += timedelta(minutes=1)
                if idx in (0,25,50):
                    hass.states[cfg["temperature_sensor"]] = State({0:"21.9",25:"21.8",50:"21.6"}[idx],now)
                await hass.tick(now)
            attrs = entity.extra_state_attributes
            p = attrs["phase_forecast"]
            self.assertEqual(p["source"], "cooling_fit")
            self.assertTrue(p["preheat"])
            self.assertAlmostEqual(entity.native_value, p["temperature"])
            self.assertEqual(attrs["predicted_temperature"],entity.native_value)
            await entity.async_will_remove_from_hass()
            self.assertIn("response_lag", hass.storage[STORE_KEY])
            restored = SENSOR.FloorHeatThermalSensor(hass, cfg)
            await restored.async_added_to_hass()
            self.assertEqual(restored.extra_state_attributes["phase_forecast"]["source"], "observed")
            self.assertTrue(restored.extra_state_attributes["history_restored"])

    def test_all_zones_opt_in_with_separate_valve_and_temperature_sources(self):
        model_configs = {entry["name"]:entry for entry in PACKAGE["sensor"]}
        for room in ROOMS:
            cfg = model_configs["floor_heat_"+room_key(room)+"_model"]
            self.assertGreater(cfg["response_lag_minutes"],0)
            for key in ("target_temperature_entity","temperature_sensor","enabled_entity","valve_switch_entity"):
                self.assertEqual(cfg[key],room[key])
