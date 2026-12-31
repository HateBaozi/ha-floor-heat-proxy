"""Execute the checked-in heating templates/scripts at an in-memory HA boundary.

Run: python -m unittest discover -s tests -p 'test_control.py' -v
Requires PyYAML and Jinja2. No network, HA instance, or hardware is accessed.
The interpreter deliberately supports only the script constructs used here;
unknown constructs fail instead of silently making a test pass. Service feedback
is simulated, so these tests do not replace HA configuration validation or prove
that a physical valve has opened.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from jinja2 import StrictUndefined
from jinja2.nativetypes import NativeEnvironment
import yaml


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = yaml.safe_load((ROOT / "examples/packages/floor_heat_curve.yaml").read_text())
ROOMS = yaml.safe_load((ROOT / "examples/climate.yaml").read_text())
TEMPLATES = {
    f"{domain}.{entity['name']}": entity["state"]
    for group in PACKAGE["template"]
    for domain in ("sensor", "binary_sensor")
    for entity in group.get(domain, [])
}
AVAILABILITY = {
    f"{domain}.{entity['name']}": entity['availability']
    for group in PACKAGE['template']
    for domain in ('sensor', 'binary_sensor')
    for entity in group.get(domain, [])
    if 'availability' in entity
}
BOILER = "climate.vaillant_plus_g9c9oxe7o9x7rp6h67ocnc_climate"
PUMP = "switch.lumi_cn_lumi_158d0001a5d316_v1_on_p_2_1"
SIGNAL = "binary_sensor.wei_neng_wai_zhi_beng"
MASTER = "input_boolean.floor_heat_automation_enabled"
PERMIT = "binary_sensor.floor_heat_boiler_permitted"
NOW = datetime(2026, 10, 21, 4, 0, tzinfo=timezone.utc)


def room_key(room):
    return room["enabled_entity"].removeprefix("input_boolean.floor_heat_").removesuffix("_enabled")


def last_switch(room):
    return f"input_datetime.floor_heat_{room_key(room)}_last_switch_at"


def closing_flag(room):
    return f"input_boolean.floor_heat_{room_key(room)}_closing"


def truth(value):
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized not in ("true", "false", "on", "off", "1", "0"):
            raise AssertionError(f"Not a boolean template result: {value!r}")
        return normalized in ("true", "on", "1")
    return bool(value)


def timestamp(value, default=None):
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return float(value)
    except (ValueError, TypeError):
        try:
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()
        except (ValueError, TypeError):
            return default


@dataclass
class State:
    entity_id: str
    state: str
    last_changed: datetime
    last_updated: datetime
    attributes: dict = field(default_factory=dict)


class States:
    def __init__(self, world):
        self.world = world
        self.items = {}

    def __getitem__(self, entity):
        return self.items.get(entity, State(entity, "unknown", self.world.now, self.world.now))

    def __getattr__(self, domain):
        return SimpleNamespace(**{
            entity.split(".", 1)[1]: state
            for entity, state in self.items.items()
            if entity.startswith(f"{domain}.")
        })

    def __call__(self, entity):
        return self[entity].state


class World:
    """Small state/service boundary; all control decisions come from the YAML."""

    def __init__(self):
        self.now = NOW
        self.states = States(self)
        self.calls = []
        self.waits = []
        self.wait_hooks = []
        self.failed_services = set()
        self.missing_feedback = set()
        self.environment = NativeEnvironment(undefined=StrictUndefined)
        for name in PACKAGE.get("input_boolean", {}):
            self.set(f"input_boolean.{name}", "off")
        for entity in (MASTER,):
            self.set(entity, "on")
        for entity in (BOILER, PUMP, SIGNAL):
            self.set(entity, "off")
        defaults = {
            "start_delta": 0.35, "stop_margin": 0.15,
            "min_on_min": 20, "min_off_min": 15,
            "boiler_start_delay_sec": 180,
            "prediction_horizon_min": 25, "residual_bias": 0.25,
        }
        for key, value in defaults.items():
            self.set(f"input_number.floor_heat_{key}", value)
        for room in ROOMS:
            self.set(room["valve_switch_entity"], "off", age=3600)
            self.set(last_switch(room), (self.now - timedelta(seconds=3600)).isoformat())
            for key in ("enabled_entity", "sensor_valid_entity"):
                self.set(room[key], "on")
            self.set(room["heat_demand_entity"], "off")
            self.set(room["temperature_sensor"], 21.6)
            self.set(room["target_temperature_entity"], 22)
            self.set(room["predicted_temperature_entity"], 21.6)
            self.set(f"sensor.floor_heat_{room_key(room)}_model", 21.6,
                     attributes={'input_valid': True, 'slope_10m': 0.0, 'slope_30m': 0.0})
            self.publish_phase(room, phase="off", observed=21.6, target=22, temperature=21.6)
            for minutes in (10, 30):
                self.set(f"sensor.floor_heat_{room_key(room)}_slope_{minutes}m", 0)
        self.set("binary_sensor.floor_heat_control_fault", "off")

    def set(self, entity, value, *, age=None, attributes=None):
        value = str(value)
        previous = self.states.items.get(entity)
        if age is not None:
            changed = self.now - timedelta(seconds=age)
        elif previous is not None and previous.state == value:
            changed = previous.last_changed
        else:
            changed = self.now
        attrs = attributes if attributes is not None else (previous.attributes if previous else {})
        self.states.items[entity] = State(entity, value, changed, self.now, attrs)

    def publish_phase(self, room, *, phase, observed, target, temperature, source="observed",
                      preheat=False, holding=False, rising=False, rate_c_per_hour=None,
                      coasting=False, advance_stop=False, target_changed_at=None, previous_target=None):
        """Publish an explicit model observation, independently of raw HA feedback."""
        model = f"sensor.floor_heat_{room_key(room)}_model"
        attrs = dict(self.states[model].attributes)
        attrs.update(input_valid=True, coasting_after_close=coasting, phase_forecast={
            "phase": phase, "observed": observed, "target": target, "temperature": temperature,
            "source": source, "preheat": preheat, "holding": holding, "rising": rising,
            "rate_c_per_hour": rate_c_per_hour, "advance_stop": advance_stop,
            "target_changed_at": target_changed_at, "previous_target": previous_target,
        })
        self.set(model, temperature, attributes=attrs)
        self.update_template(room["predicted_temperature_entity"])

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)

    def feedback(self, room, value, *, age=None, run_automation=True):
        """Deliver a real state edge and optionally run the checked-in handler."""
        entity = room["valve_switch_entity"]
        previous = self.states[entity]
        self.set(entity, value, age=age)
        if run_automation:
            automation = next(a for a in PACKAGE["automation"] if a["id"] == "floor_heat_track_valve_feedback")
            self.sequence(automation["action"], {"trigger": SimpleNamespace(
                entity_id=entity, from_state=previous, to_state=self.states[entity])})

    def render(self, value, variables=None):
        if isinstance(value, dict):
            return {key: self.render(item, variables) for key, item in value.items()}
        if isinstance(value, list):
            return [self.render(item, variables) for item in value]
        if not isinstance(value, str) or not any(token in value for token in ("{{", "{%")):
            return value
        context = {
            "states": self.states,
            "is_state": lambda entity, state: self.states(entity) == state,
            "state_attr": lambda entity, name: self.states[entity].attributes.get(name),
            "now": lambda: self.now,
            "as_timestamp": timestamp,
            "expand": lambda entities: [self.states[entity] for entity in entities],
        }
        context.update(variables or {})
        result = self.environment.from_string(value).render(context)
        if isinstance(result, str):
            result = result.strip()
        return result

    def template(self, entity, *, previous=None):
        previous = self.states(entity) if previous is None else previous
        context = {"this": SimpleNamespace(state=previous)}
        if entity in AVAILABILITY and not truth(self.render(AVAILABILITY[entity], context)):
            return None
        return self.render(TEMPLATES[entity], context)

    def update_template(self, entity, *, previous=None):
        value = self.template(entity, previous=previous)
        if entity.startswith("binary_sensor."):
            value = "on" if truth(value) else "off"
        self.set(entity, value)
        return value

    def conditions(self, conditions, variables):
        if isinstance(conditions, dict):
            conditions = [conditions]
        return all(self.condition(condition, variables) for condition in conditions)

    def condition(self, condition, variables):
        kind = condition["condition"]
        if kind == "template":
            return truth(self.render(condition["value_template"], variables))
        if kind == "state":
            return self.states(self.render(condition["entity_id"], variables)) == condition["state"]
        raise AssertionError(f"Unsupported condition: {condition}")

    def script(self, name, **variables):
        self.sequence(PACKAGE["script"][name]["sequence"], variables)

    def sequence(self, sequence, variables):
        for step in sequence:
            if "condition" in step:
                if not self.condition(step, variables):
                    return
            elif "variables" in step:
                for key, value in step["variables"].items():
                    variables[key] = self.render(value, variables)
            elif "choose" in step:
                for branch in step["choose"]:
                    if self.conditions(branch["conditions"], variables):
                        self.sequence(branch["sequence"], variables)
                        break
                else:
                    self.sequence(step.get("default", []), variables)
            elif "if" in step:
                branch = "then" if self.conditions(step["if"], variables) else "else"
                self.sequence(step.get(branch, []), variables)
            elif "repeat" in step:
                repeat = step["repeat"]
                for item in self.render(repeat["for_each"], variables):
                    self.sequence(repeat["sequence"], {**variables, "repeat": SimpleNamespace(item=item)})
            elif "wait_template" in step:
                for predicate, callback in list(self.wait_hooks):
                    if predicate(step["wait_template"]):
                        self.wait_hooks.remove((predicate, callback))
                        callback(self)
                completed = truth(self.render(step["wait_template"], variables))
                self.waits.append(completed)
                variables["wait"] = SimpleNamespace(completed=completed)
                if not completed and not step.get("continue_on_timeout", False):
                    return
            elif "action" in step:
                action = step["action"]
                data = self.render(step.get("data", {}), variables)
                if action.startswith("script."):
                    self.script(action.removeprefix("script."), **data)
                    continue
                entity = self.render(step.get("target", {}).get("entity_id"), variables)
                if action == "floor_heat_proxy.device_command":
                    variables[step["response_variable"]] = {"feedback_timeout": 5}
                    entity = data["entity_id"]
                    command = data["command"]
                    action = "climate.set_hvac_mode" if entity.startswith("climate.") else "switch.turn_" + command
                    data = {"hvac_mode": command} if entity.startswith("climate.") else {}
                self.calls.append((action, entity, data))
                if (action, entity) in self.failed_services:
                    if not step.get("continue_on_error", False) and "response_variable" not in step:
                        raise RuntimeError(f"Simulated failure: {action} {entity}")
                    continue
                if (action, entity) in self.missing_feedback:
                    continue
                if action == "climate.set_hvac_mode":
                    self.set(entity, data["hvac_mode"])
                elif action in ("switch.turn_on", "switch.turn_off"):
                    self.set(entity, "on" if action.endswith("turn_on") else "off")
                elif action in ("input_boolean.turn_on", "input_boolean.turn_off"):
                    self.set(entity, "on" if action.endswith("turn_on") else "off")
                elif action == "input_datetime.set_datetime":
                    self.set(entity, datetime.fromtimestamp(float(data["timestamp"]), timezone.utc).isoformat())
                elif action == "floor_heat_proxy.command_result":
                    pass
                elif action.startswith("persistent_notification."):
                    pass
                else:
                    raise AssertionError(f"Unsupported action: {action}")
            else:
                raise AssertionError(f"Unsupported script step: {step}")

    def evaluate(self, room):
        self.script("floor_heat_evaluate_room", valve_entity=room["valve_switch_entity"],
                    heat_demand_entity=room["heat_demand_entity"], last_switch_entity=last_switch(room))

    def hardware_calls(self):
        return [call for call in self.calls if call[0].startswith(("switch.", "climate."))]


class DemandTests(unittest.TestCase):
    def test_each_room_starts_only_on_its_own_admitted_closed_phase_forecast(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                demand = room["heat_demand_entity"]
                world.set(room["temperature_sensor"], 21.4)
                world.set(room["target_temperature_entity"], 21.5)
                forecast = dict(phase="off", observed=21.4, target=21.5,
                                temperature=21.25, source="cooling_fit")
                world.publish_phase(room, **forecast)
                self.assertEqual(world.update_template(demand), "off")
                world.publish_phase(room, **forecast, preheat=True)
                self.assertEqual(world.update_template(demand), "on")
                world.set(room["valve_switch_entity"], "off", age=300)
                world.evaluate(room)
                self.assertEqual(world.hardware_calls(), [])

    def test_missing_phase_cannot_start_or_retain_a_request(self):
        for room in ROOMS:
            world = World()
            model = f"sensor.floor_heat_{room_key(room)}_model"
            world.set(model, 21.6, attributes={"input_valid": True})
            for valve, previous in (("off", "off"), ("on", "on")):
                with self.subTest(room=room_key(room), valve=valve):
                    world.set(room["valve_switch_entity"], valve)
                    self.assertEqual(world.update_template(room["heat_demand_entity"], previous=previous), "off")

    def test_only_active_request_survives_five_seconds_of_input_skew(self):
        for edge in ("valve", "temperature"):
            with self.subTest(edge=edge):
                room = ROOMS[0]
                world = World()
                demand = room["heat_demand_entity"]
                if edge == "valve":
                    world.set(room["valve_switch_entity"], "on")
                else:
                    world.set(room["temperature_sensor"], 21.7)
                self.assertEqual(world.update_template(demand, previous="off"), "off")
                self.assertEqual(world.update_template(demand, previous="on"), "on")
                world.advance(5)
                self.assertEqual(world.update_template(demand), "on")
                world.advance(0.01)
                self.assertEqual(world.update_template(demand), "off")

    def test_temperature_limit_and_lowered_target_cancel_during_skew(self):
        for edge in ("temperature", "target", "holding_rebound"):
            with self.subTest(edge=edge):
                room = ROOMS[0]
                world = World()
                world.set(room["valve_switch_entity"], "on")
                world.publish_phase(room, phase="on", observed=21.6, target=22,
                                    temperature=21.6, holding=edge != "temperature")
                if edge != "target":
                    world.set(room["temperature_sensor"], 22)
                else:
                    world.set(room["target_temperature_entity"], 21)
                self.assertEqual(world.update_template(room["heat_demand_entity"], previous="on"), "off")

    def test_open_demand_survives_target_skew_while_still_cold(self):
        for room in ROOMS:
            for goal, new_goal, temp in ((21.5, 22, 21.2), (22.5, 22, 21.7)):
                for first in ("helper", "model"):
                    with self.subTest(room=room_key(room), first=first, goal=goal, new_goal=new_goal):
                        world = World()
                        demand = room["heat_demand_entity"]
                        target = room["target_temperature_entity"]
                        world.set(room["temperature_sensor"], temp)
                        world.set(room["valve_switch_entity"], "on", age=3600)
                        world.set(target, goal, age=3600)
                        world.publish_phase(room, phase="on", observed=temp, target=goal,
                                            temperature=temp, target_changed_at=world.now.timestamp()-3600)
                        world.set(demand, "on")
                        forecast = dict(phase="on", observed=temp, target=new_goal,
                                        temperature=temp, target_changed_at=world.now.timestamp(), previous_target=goal)
                        if first == "helper":
                            world.set(target, new_goal)
                        else:
                            world.publish_phase(room, **forecast)
                        self.assertEqual(world.update_template(demand), "on")
                        world.advance(5)
                        self.assertEqual(world.update_template(demand), "on")
                        if first == "helper":
                            world.publish_phase(room, **forecast)
                        else:
                            world.set(target, new_goal)
                        self.assertEqual(world.update_template(demand), "on")

    def test_target_mismatch_times_out_in_both_orders(self):
        for first in ("helper", "model"):
            with self.subTest(first=first):
                room = ROOMS[0]
                world = World()
                goal = room["target_temperature_entity"]
                world.set(room["valve_switch_entity"], "on", age=3600)
                world.set(goal, 22, age=3600)
                if first == "helper":
                    world.publish_phase(room, phase="on", observed=21.6, target=22, temperature=21.6,
                                        target_changed_at=world.now.timestamp()-3600)
                    world.set(goal, 22.5)
                else:
                    world.publish_phase(room, phase="on", observed=21.6, target=22.5, temperature=21.6,
                                        target_changed_at=world.now.timestamp())
                world.advance(5.01)
                self.assertEqual(world.update_template(room["heat_demand_entity"], previous="on"), "off")

    def test_lowered_target_cancels_preheat_and_an_open_room_already_warm(self):
        for valve in ("on", "off"):
            for first in ("helper", "model"):
                with self.subTest(valve=valve, first=first):
                    room = ROOMS[1]
                    world = World()
                    target = room["target_temperature_entity"]
                    world.set(target, 22, age=3600)
                    world.set(room["valve_switch_entity"], valve, age=3600)
                    world.publish_phase(room, phase=valve, observed=21.6, target=22, temperature=21.5,
                                        holding=valve=="on", preheat=valve=="off",
                                        target_changed_at=world.now.timestamp()-3600)
                    if first == "helper":
                        world.set(target, 21.5)
                    else:
                        world.publish_phase(room, phase=valve, observed=21.6, target=21.5,
                                            temperature=21.6, target_changed_at=world.now.timestamp(), previous_target=22)
                    self.assertEqual(world.update_template(room["heat_demand_entity"], previous="on"), "off")

    def test_raise_target_while_valve_closed_starts_when_phase_matches(self):
        room = ROOMS[1]
        world = World()
        goal = room["target_temperature_entity"]
        world.set(goal, 21.5, age=3600)
        world.publish_phase(room, phase="off", observed=21.6, target=21.5, temperature=21.6)
        world.set(goal, 22.5)
        self.assertEqual(world.update_template(room["heat_demand_entity"], previous="off"), "on")
        world.publish_phase(room, phase="off", observed=21.6, target=22.5, temperature=21.6,
                            target_changed_at=world.now.timestamp())
        self.assertEqual(world.update_template(room["heat_demand_entity"], previous="off"), "on")

    def test_opening_valve_residual_does_not_drop_existing_demand_all_rooms(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                predicted = room["predicted_temperature_entity"]
                demand = room["heat_demand_entity"]
                self.assertAlmostEqual(float(world.update_template(predicted)), 21.6)
                self.assertEqual(world.update_template(demand), "on")
                world.set(room["valve_switch_entity"], "on")
                # Valve opening alone no longer injects an immediate thermal offset.
                self.assertAlmostEqual(float(world.update_template(predicted)), 21.6)
                world.publish_phase(room, phase="on", observed=21.6, target=22,
                                    temperature=21.85, source="delivery_estimate")
                self.assertAlmostEqual(float(world.update_template(predicted)), 21.85)
                self.assertEqual(world.update_template(demand), "on")
                world.advance(1201)
                self.assertEqual(world.update_template(demand), "on")

    def test_retained_valve_does_not_reactivate_stopped_demand(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                demand = room["heat_demand_entity"]
                world.set(room["valve_switch_entity"], "on", age=1400)
                world.set(demand, "on")
                world.set(room["temperature_sensor"], 21.7)
                world.publish_phase(room, phase="on", observed=21.7, target=22,
                                    temperature=22.05, source="delivery_estimate")
                self.assertEqual(world.update_template(demand), "off")
                world.publish_phase(room, phase="on", observed=21.7, target=22,
                                    temperature=21.9, source="delivery_estimate")
                self.assertEqual(world.update_template(demand), "off")

    def test_target_reached_overrides_minimum_on_time(self):
        world = World()
        room = ROOMS[0]
        world.set(room["valve_switch_entity"], "on", age=5)
        world.set(room["temperature_sensor"], 22)
        world.publish_phase(room, phase="on", observed=22, target=22, temperature=22)
        self.assertFalse(truth(world.template(room["heat_demand_entity"], previous="on")))

    def test_disabled_invalid_or_unavailable_stops_demand(self):
        room = ROOMS[0]
        for key, value in (("enabled_entity", "off"), ("sensor_valid_entity", "off"),
                           ("valve_switch_entity", "unavailable"), ("temperature_sensor", "unknown"),
                           ("predicted_temperature_entity", "unknown"), ("target_temperature_entity", "unknown")):
            with self.subTest(key=key):
                world = World()
                world.set(room["valve_switch_entity"], "on", age=10)
                world.set(room[key], value)
                self.assertFalse(truth(world.template(room["heat_demand_entity"], previous="on")))

    def test_unknown_previous_state_can_recover_active_room(self):
        world = World()
        room = ROOMS[0]
        world.set(room["valve_switch_entity"], "on", age=100)
        world.set(room["temperature_sensor"], 21.8)
        world.publish_phase(room, phase="on", observed=21.8, target=22, temperature=21.95, source="delivery_estimate")
        self.assertTrue(truth(world.template(room["heat_demand_entity"], previous="unknown")))
        self.assertFalse(truth(world.template(room["heat_demand_entity"], previous="off")))


class ChildComfortControlTests(unittest.TestCase):
    flag = "input_boolean.floor_heat_er_tong_fang_predictive_control"
    model = "sensor.floor_heat_er_tong_fang_model"

    def setUp(self):
        self.world = World()
        self.room = next(r for r in ROOMS if room_key(r) == "er_tong_fang")
        self.world.set(self.flag, "on")
        self.publish("off", "open")

    def publish(self, valve, action, temp=21.8, goal=22, coast=False, **advice):
        w, r = self.world, self.room
        w.set(r["temperature_sensor"], temp)
        w.set(r["target_temperature_entity"], goal)
        w.set(r["valve_switch_entity"], valve)
        w.publish_phase(r, phase=valve, observed=temp, target=goal, temperature=temp, coasting=coast)
        w.states[self.model].attributes["comfort_forecast"] = {
            "action": action, "upper": goal + .3, **advice,
        }

    def demand(self, previous="off"):
        return truth(self.world.template(self.room["heat_demand_entity"], previous=previous))

    def test_all_rooms_have_independent_predictive_control_and_rollback_to_legacy(self):
        self.assertTrue(self.demand())  # 21.8, original model has no cooling fit
        for r in ROOMS:
            key = room_key(r)
            flag = f"input_boolean.floor_heat_{key}_predictive_control"
            model = f"sensor.floor_heat_{key}_model"
            tpl = TEMPLATES[r["heat_demand_entity"]]
            self.assertIn("comfort_forecast", tpl)
            self.assertIn(flag, tpl)
            # Turning on one room's predictive control does not affect other rooms' default legacy mode.
            if r != self.room:
                self.world.set(r["temperature_sensor"], 21.8)
                self.world.publish_phase(r, phase="off", observed=21.8, target=22, temperature=21.8, coasting=False)
                self.world.states[model].attributes["comfort_forecast"] = {"action": "open", "upper": 22.3}
                self.assertFalse(truth(self.world.template(r["heat_demand_entity"], previous="off")))
                self.world.set(flag, "on")
                self.assertTrue(truth(self.world.template(r["heat_demand_entity"], previous="off")))
                self.world.set(flag, "off")
                self.assertFalse(truth(self.world.template(r["heat_demand_entity"], previous="off")))
        self.world.set(self.flag, "off")
        self.assertFalse(self.demand())
        self.publish("off", "wait", 21.6)
        self.assertTrue(self.demand())
        self.world.set(self.flag, "on")
        self.assertFalse(self.demand())
        self.world.set(self.flag, "unknown")
        self.assertFalse(self.demand())

    def test_unavailable_input_overrides_on_request_and_minimum_on_time(self):
        for entity, value in [(MASTER, "off"), (self.room["enabled_entity"], "off"),
                              (self.room["sensor_valid_entity"], "off"), (closing_flag(self.room), "on"),
                              (self.room["valve_switch_entity"], "unavailable"),
                              (self.room["target_temperature_entity"], "unknown"),
                              (self.room["temperature_sensor"], "unavailable"), (self.model, "unavailable")]:
            with self.subTest(entity=entity):
                self.setUp()
                self.publish("on", "hold")
                self.assertTrue(self.demand("on"))
                self.world.set(entity, value)
                self.assertFalse(self.demand("on"))
        for payload in ({}, {"action": "unavailable", "reason": "stale_room_report"},
                        {"action": "unavailable", "reason": "observer_error"}, None):
            with self.subTest(payload=payload):
                self.setUp()
                self.publish("on", "hold")
                self.world.states[self.model].attributes["comfort_forecast"] = payload
                self.assertFalse(self.demand("on"))

    def test_stale_sensor_and_silent_model_withdraw_demand_independently(self):
        self.publish("on", "hold")
        self.world.advance(181)
        self.assertFalse(self.demand("on"))
        # At 95 min with a fresh model heartbeat, active heating still holds (within 4h cap).
        self.world.advance(5520)
        self.world.set(self.model, 21.8)
        self.assertTrue(self.demand("on"))
        # Past 4 hours (14400 s), a model heartbeat cannot freshen a silent room sensor.
        self.world.advance(8700)
        self.world.set(self.model, 21.8)
        self.assertFalse(self.demand("on"))
        self.world.set(self.room["temperature_sensor"], 21.8)
        self.assertTrue(self.demand("on"))

    def test_protective_close_is_immediate_and_hold_cannot_reactivate_a_retained_valve(self):
        self.publish("on", "hold")
        self.assertTrue(self.demand("on"))
        for previous in ("off", "unknown", "unavailable"):
            self.assertFalse(self.demand(previous))
        self.publish("on", "close", reason="peak_if_continue", peak_if_continue=22.35)
        self.assertFalse(self.demand("on"))  # including the first 20 minutes
        self.publish("off", "open", coast=True)
        self.assertFalse(self.demand())
        self.publish("off", "open", temp=22.0)
        self.assertFalse(self.demand())  # the present on-phase forecast would immediately stop
        self.publish("on", "hold", temp=22.4)
        self.assertFalse(self.demand("on"))

    def test_only_a_supported_coast_release_can_wait_for_the_minimum_on_time(self):
        self.publish("on", "close", reason="coast_to_target", peak_if_continue=22.1)
        self.assertTrue(self.demand("on"))
        self.assertFalse(self.demand("off"))
        for peak in (None, 22.3, 22.4):
            with self.subTest(peak=peak):
                self.publish("on", "close", reason="coast_to_target", peak_if_continue=peak)
                self.assertFalse(self.demand("on"))
        self.publish("on", "close", reason="coast_to_target", peak_if_continue=22.1)
        self.world.states[self.model].attributes["phase_forecast"].update(
            target_changed_at=self.world.now.timestamp(), previous_target=22.5)
        self.assertFalse(self.demand("on"))
        self.world.advance(20 * 60)
        self.publish("on", "close", reason="coast_to_target", peak_if_continue=22.1)
        self.assertFalse(self.demand("on"))

    def test_clock_skew_between_room_and_valve_feedback_only_bridges_existing_heat(self):
        self.world.set(self.room["valve_switch_entity"], "on")
        self.assertTrue(self.demand("on"))
        self.assertFalse(self.demand("off"))
        self.world.advance(6)
        self.assertFalse(self.demand("on"))
        self.publish("on", "hold")
        self.world.set(self.room["temperature_sensor"], 21.7)
        self.assertTrue(self.demand("on"))
        self.world.advance(6)
        self.assertFalse(self.demand("on"))

    def test_stale_model_cannot_admit_request_during_target_change(self):
        self.world.set(self.room["target_temperature_entity"], 22.5)
        self.assertFalse(self.demand())
        self.publish("off", "open", goal=22.5)
        self.assertTrue(self.demand())
        self.publish("on", "hold", goal=22.5)
        self.world.set(self.room["target_temperature_entity"], 21.5)
        self.assertFalse(self.demand("on"))


class IncidentRegressionTests(unittest.TestCase):
    def test_zero_demand_stops_heat_then_keeps_retrying_failed_valve(self):
        for failure_mode in ("failed_services", "missing_feedback"):
            with self.subTest(failure_mode=failure_mode):
                world = World()
                room = ROOMS[1]
                valve = room["valve_switch_entity"]
                world.set(valve, "on", age=3600)
                world.set(BOILER, "heat")
                world.set(PUMP, "on")
                getattr(world, failure_mode).add(("switch.turn_off", valve))
                world.script("floor_heat_reconcile")
                calls = world.hardware_calls()
                self.assertEqual([c[:2] for c in calls[:3]], [
                    ("climate.set_hvac_mode", BOILER), ("switch.turn_off", PUMP),
                    ("switch.turn_off", valve)])
                self.assertEqual(world.states(BOILER), "off")
                self.assertEqual(world.states(PUMP), "off")
                self.assertEqual(world.states(valve), "on")
                self.assertEqual(world.states(room["heat_demand_entity"]), "off")
                for _ in range(4):
                    world.advance(30)
                    world.script("floor_heat_reconcile")
                closes = [c for c in world.hardware_calls() if c[:2] == ("switch.turn_off", valve)]
                self.assertEqual(len(closes), 5)
                self.assertFalse(any(c[2].get("hvac_mode") == "heat" for c in world.hardware_calls()))
                getattr(world, failure_mode).clear()
                world.script("floor_heat_reconcile")
                self.assertEqual(world.states(valve), "off")
                self.assertEqual(world.states(BOILER), "off")

    def test_overtemperature_lower_target_and_disable_close_after_boiler_stop(self):
        for reason in ("overtemperature", "lower_target", "disable"):
            with self.subTest(reason=reason):
                world = World()
                room = ROOMS[1]
                world.set(room["valve_switch_entity"], "on", age=5)
                world.set(room["heat_demand_entity"], "on")
                world.publish_phase(room, phase="on", observed=21.6, target=22, temperature=21.6)
                world.set(BOILER, "heat")
                if reason == "overtemperature":
                    world.set(room["temperature_sensor"], 25)
                    world.set(room["predicted_temperature_entity"], 25)
                elif reason == "lower_target":
                    world.set(room["target_temperature_entity"], 20)
                else:
                    world.set(room["enabled_entity"], "off")
                self.assertEqual(world.update_template(room["heat_demand_entity"]), "off")
                world.script("floor_heat_reconcile")
                self.assertEqual(world.states(BOILER), "off")
                self.assertEqual(world.states(room["valve_switch_entity"]), "off")


class ValveTests(unittest.TestCase):
    def test_restored_pending_close_clears_from_existing_off_readback(self):
        world = World()
        room = ROOMS[0]
        valve = room["valve_switch_entity"]
        world.set(closing_flag(room), "on")
        world.set(room["heat_demand_entity"], "on")
        # The off arrived before feedback automation registration at restart.
        world.feedback(room, "off", age=60, run_automation=False)
        saved_timestamp = world.states(last_switch(room))
        world.evaluate(room)
        self.assertEqual(world.states(closing_flag(room)), "off")
        self.assertEqual(world.hardware_calls(), [])
        self.assertEqual(world.states(last_switch(room)), saved_timestamp)
        world.advance(839)
        world.evaluate(room)
        self.assertEqual(world.states(valve), "off")
        world.advance(1)
        world.evaluate(room)
        self.assertEqual(world.states(valve), "on")

    def test_close_flag_is_set_before_command_and_cleared_by_off_feedback(self):
        world = World()
        room = ROOMS[0]
        valve = room["valve_switch_entity"]
        world.set(valve, "on", age=3600)
        world.missing_feedback.add(("switch.turn_off", valve))
        world.evaluate(room)
        flag_call = ("input_boolean.turn_on", closing_flag(room), {})
        close_call = ("switch.turn_off", valve, {})
        self.assertLess(world.calls.index(flag_call), world.calls.index(close_call))
        self.assertEqual(world.states(closing_flag(room)), "on")
        world.feedback(room, "on")
        self.assertEqual(world.states(closing_flag(room)), "on")
        world.feedback(room, "off")
        self.assertEqual(world.states(closing_flag(room)), "off")

    def test_returning_demand_finishes_pending_close_before_any_reopen(self):
        world = World()
        room = ROOMS[0]
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(room["heat_demand_entity"], "on")
        world.set(closing_flag(room), "on")
        world.evaluate(room)
        self.assertEqual(world.hardware_calls(), [("switch.turn_off", room["valve_switch_entity"], {})])
        world.feedback(room, "off")
        world.evaluate(room)
        self.assertEqual(world.states(room["valve_switch_entity"]), "off")
        world.advance(900)
        world.evaluate(room)
        self.assertEqual(world.states(room["valve_switch_entity"]), "on")

    def test_pending_close_is_not_a_replacement_water_path(self):
        world = World()
        current_room, closing_room = ROOMS[:2]
        for room in (current_room, closing_room):
            world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(closing_room["heat_demand_entity"], "on")
        world.set(closing_flag(closing_room), "on")
        world.set(BOILER, "heat")
        world.evaluate(current_room)
        self.assertEqual(world.hardware_calls(), [])

    def test_minimum_off_is_900_seconds_not_boiler_delay(self):
        for age, expected in ((180, "off"), (899, "off"), (900, "on")):
            with self.subTest(age=age):
                world = World()
                room = ROOMS[0]
                world.set(room["valve_switch_entity"], "off", age=age)
                world.set(room["heat_demand_entity"], "on")
                world.evaluate(room)
                self.assertEqual(world.states(room["valve_switch_entity"]), expected)

    def test_newer_actual_feedback_beats_old_helper(self):
        world = World()
        room = ROOMS[0]
        world.set(room["valve_switch_entity"], "off", age=60)
        world.set(room["heat_demand_entity"], "on")
        world.evaluate(room)
        self.assertEqual(world.hardware_calls(), [])

    def test_newer_helper_is_also_respected(self):
        world = World()
        room = ROOMS[0]
        world.set(last_switch(room), (world.now - timedelta(seconds=100)).isoformat())
        world.set(room["heat_demand_entity"], "on")
        world.evaluate(room)
        self.assertEqual(world.hardware_calls(), [])

    def test_unavailable_valve_is_not_treated_as_off(self):
        for value in ("unknown", "unavailable", "none"):
            with self.subTest(value=value):
                world = World()
                room = ROOMS[0]
                world.set(room["valve_switch_entity"], value, age=3600)
                world.set(room["heat_demand_entity"], "on")
                world.evaluate(room)
                self.assertEqual(world.hardware_calls(), [])
                self.assertFalse(truth(world.template(f"binary_sensor.floor_heat_{room_key(room)}_valve_available")))

    def test_last_valve_requires_all_three_shutdown_confirmations(self):
        for entity, unsafe in ((BOILER, "heat"), (SIGNAL, "on"), (PUMP, "on"),
                               (BOILER, "unavailable"), (SIGNAL, "unavailable"), (PUMP, "unavailable")):
            with self.subTest(entity=entity, state=unsafe):
                world = World()
                room = ROOMS[0]
                world.set(room["valve_switch_entity"], "on", age=3600)
                world.set(entity, unsafe)
                world.evaluate(room)
                self.assertEqual(world.hardware_calls(), [])
                self.assertEqual(world.states(room["valve_switch_entity"]), "on")

    def test_last_valve_closes_when_all_three_confirm_off(self):
        world = World()
        room = ROOMS[0]
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.evaluate(room)
        self.assertEqual(world.states(room["valve_switch_entity"]), "off")

    def test_other_mature_requested_valve_allows_non_last_valve_to_close(self):
        world = World()
        for room in ROOMS[:2]:
            world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(ROOMS[1]["heat_demand_entity"], "on")
        world.set(BOILER, "heat")
        world.set(SIGNAL, "on")
        world.set(PUMP, "on")
        world.evaluate(ROOMS[0])
        world.evaluate(ROOMS[1])
        self.assertEqual(world.states(ROOMS[0]["valve_switch_entity"]), "off")
        self.assertEqual(world.states(ROOMS[1]["valve_switch_entity"]), "on")

    def test_newly_opened_requested_valve_cannot_replace_existing_water_path(self):
        world = World()
        old_room, new_room = ROOMS[:2]
        world.set(old_room["valve_switch_entity"], "on", age=3600)
        world.set(new_room["valve_switch_entity"], "on", age=179)
        world.set(new_room["heat_demand_entity"], "on")
        world.set(BOILER, "heat")
        world.set(SIGNAL, "on")
        world.set(PUMP, "on")
        world.evaluate(old_room)
        self.assertEqual(world.hardware_calls(), [])
        world.advance(1)
        world.evaluate(old_room)
        self.assertEqual(world.states(old_room["valve_switch_entity"]), "off")

    def test_other_open_valve_without_valid_enabled_demand_is_not_a_replacement(self):
        old_room, new_room = ROOMS[:2]
        for field in ("heat_demand_entity", "sensor_valid_entity", "enabled_entity"):
            with self.subTest(field=field):
                world = World()
                world.set(old_room["valve_switch_entity"], "on", age=3600)
                world.set(new_room["valve_switch_entity"], "on", age=3600)
                world.set(new_room["heat_demand_entity"], "on")
                world.set(new_room[field], "off")
                world.set(BOILER, "heat")
                world.evaluate(old_room)
                self.assertEqual(world.hardware_calls(), [])

    def test_two_rooms_without_demand_preserve_water_paths_during_run_on(self):
        world = World()
        for room in ROOMS[:2]:
            world.set(room["valve_switch_entity"], "on", age=3600)
            world.missing_feedback.add(("switch.turn_off", room["valve_switch_entity"]))
        world.set(BOILER, "heat")
        world.set(SIGNAL, "on")
        world.set(PUMP, "on")
        for room in ROOMS[:2]:
            world.evaluate(room)
        self.assertEqual(world.hardware_calls(), [])
        self.assertTrue(all(world.states(room["valve_switch_entity"]) == "on" for room in ROOMS[:2]))

    def test_failed_readback_and_recovery_are_reported_to_device_counter(self):
        world = World()
        room = ROOMS[0]
        valve = room["valve_switch_entity"]
        world.set(room["heat_demand_entity"], "on")
        world.missing_feedback.add(("switch.turn_on", valve))
        world.evaluate(room)
        self.assertEqual(world.waits, [False])
        self.assertTrue(any(call[0] == "floor_heat_proxy.command_result" and not call[2]["success"] for call in world.calls))
        world.missing_feedback.clear()
        world.evaluate(room)
        self.assertEqual(world.waits, [False, True])
        self.assertEqual(world.calls[-1][0], "floor_heat_proxy.command_result")
        self.assertTrue(world.calls[-1][2]["success"])

    def test_failed_open_does_not_write_timestamp(self):
        world = World()
        room = ROOMS[0]
        original = world.states(last_switch(room))
        world.set(room["heat_demand_entity"], "on")
        world.failed_services.add(("switch.turn_on", room["valve_switch_entity"]))
        world.evaluate(room)
        self.assertEqual(world.states(last_switch(room)), original)
        self.assertEqual(world.states(room["valve_switch_entity"]), "off")

    def test_feedback_automation_records_actual_transition_time(self):
        world = World()
        room = ROOMS[0]
        valve = room["valve_switch_entity"]
        world.set(valve, "on", age=17)
        automation = next(a for a in PACKAGE["automation"] if a["id"] == "floor_heat_track_valve_feedback")
        world.sequence(automation["action"], {"trigger": SimpleNamespace(entity_id=valve, to_state=world.states[valve])})
        self.assertEqual(timestamp(world.states(last_switch(room))), world.states[valve].last_changed.timestamp())


class PermitTests(unittest.TestCase):
    def test_closing_valve_with_returning_demand_never_grants_permission(self):
        for flag_value in ("on", "unknown", "unavailable"):
            with self.subTest(flag_value=flag_value):
                world = World()
                room = ROOMS[0]
                world.set(room["heat_demand_entity"], "on")
                world.set(room["valve_switch_entity"], "on", age=3600)
                world.set(closing_flag(room), flag_value)
                self.assertFalse(truth(world.template(PERMIT)))

    def test_demand_and_mature_valve_must_belong_to_same_room(self):
        world = World()
        new_room, old_room = ROOMS[:2]
        world.set(new_room["heat_demand_entity"], "on")
        world.set(new_room["valve_switch_entity"], "on", age=179)
        world.set(old_room["valve_switch_entity"], "on", age=3600)
        self.assertFalse(truth(world.template(PERMIT)))
        world.advance(1)
        self.assertTrue(truth(world.template(PERMIT)))

    def test_permission_rechecks_actual_transition_time(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=10)
        self.assertFalse(truth(world.template(PERMIT)))
        world.advance(170)
        self.assertTrue(truth(world.template(PERMIT)))

    def test_room_and_system_prerequisites_are_required(self):
        room = ROOMS[0]
        for entity, value in ((MASTER, "off"), (BOILER, "unavailable"), (PUMP, "unknown"),
                              (SIGNAL, "unknown"), (room["enabled_entity"], "off"),
                              (room["sensor_valid_entity"], "off"), (room["valve_switch_entity"], "unavailable")):
            with self.subTest(entity=entity):
                world = World()
                world.set(room["heat_demand_entity"], "on")
                world.set(room["valve_switch_entity"], "on", age=1000)
                world.set(entity, value)
                self.assertFalse(truth(world.template(PERMIT)))

    def test_valve_recovery_restarts_open_wait(self):
        world = World()
        room = ROOMS[0]
        valve = room["valve_switch_entity"]
        world.set(room["heat_demand_entity"], "on")
        world.set(valve, "unavailable", age=3600)
        self.assertFalse(truth(world.template(PERMIT)))
        world.set(valve, "on")
        world.advance(179)
        self.assertFalse(truth(world.template(PERMIT)))
        world.advance(1)
        self.assertTrue(truth(world.template(PERMIT)))

    def test_active_external_pump_signal_requires_confirmed_pump_on(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(SIGNAL, "on")
        self.assertFalse(truth(world.template(PERMIT)))
        world.set(PUMP, "on")
        self.assertTrue(truth(world.template(PERMIT)))


class ReconcileTests(unittest.TestCase):
    def test_delayed_close_and_reversed_demand_do_not_remove_all_water_paths(self):
        world = World()
        closing_room, remaining_room = ROOMS[:2]
        closing_valve = closing_room["valve_switch_entity"]
        remaining_valve = remaining_room["valve_switch_entity"]
        for room in (closing_room, remaining_room):
            world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(remaining_room["heat_demand_entity"], "on")
        for entity, state in ((BOILER, "heat"), (SIGNAL, "on"), (PUMP, "on")):
            world.set(entity, state)
        world.missing_feedback.add(("switch.turn_off", closing_valve))

        def reverse_demand_during_close_wait(current_world):
            current_world.set(closing_room["heat_demand_entity"], "on")
            current_world.set(remaining_room["heat_demand_entity"], "off")

        world.wait_hooks.append((lambda template: "valve_entity" in template,
                                 reverse_demand_during_close_wait))
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(closing_flag(closing_room)), "on")
        self.assertEqual(world.states(closing_valve), "on")
        self.assertEqual(world.states(remaining_valve), "on")
        self.assertFalse(truth(world.template(PERMIT)))
        self.assertEqual(world.states(BOILER), "off")
        self.assertNotIn(("switch.turn_off", remaining_valve, {}), world.hardware_calls())

        # A later periodic pass must still remember the outstanding A close.
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(remaining_valve), "on")
        self.assertEqual(world.states(closing_flag(closing_room)), "on")

        # The delayed physical A off arrives after B's evaluation. B is retained.
        world.feedback(closing_room, "off")
        self.assertEqual(world.states(closing_flag(closing_room)), "off")
        self.assertEqual(world.states(remaining_valve), "on")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(remaining_valve), "on")
        self.assertEqual(world.states(BOILER), "off")

    def test_final_pump_recheck_stops_boiler_after_feedback_loss(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=3600)

        def fail_pump_after_boiler_start(current_world):
            current_world.set(SIGNAL, "on")
            current_world.set(PUMP, "unavailable")

        world.wait_hooks.append((lambda template: BOILER in template and "'heat'" in template,
                                 fail_pump_after_boiler_start))
        world.script("floor_heat_reconcile")
        self.assertFalse(world.wait_hooks, "The test must reach the real boiler-start wait")
        self.assertEqual(world.states(BOILER), "off")
        self.assertEqual(world.states(room["valve_switch_entity"]), "on")
        boiler_commands = [call[2]["hvac_mode"] for call in world.calls if call[0] == "climate.set_hvac_mode"]
        self.assertEqual(boiler_commands, ["heat", "off"])

    def test_start_waits_for_confirmed_open_and_actual_delay(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.hardware_calls(), [("switch.turn_on", room["valve_switch_entity"], {})])
        world.advance(179)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "off")
        world.advance(1)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "heat")

    def test_boiler_start_delay_parameter_is_effective(self):
        world = World()
        room = ROOMS[0]
        world.set("input_number.floor_heat_boiler_start_delay_sec", 240)
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=180)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "off")
        world.advance(60)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "heat")

    def test_failed_valve_open_never_starts_boiler(self):
        for failure_mode in ("failed_services", "missing_feedback"):
            with self.subTest(mode=failure_mode):
                world = World()
                room = ROOMS[0]
                world.set(room["heat_demand_entity"], "on")
                getattr(world, failure_mode).add(("switch.turn_on", room["valve_switch_entity"]))
                world.script("floor_heat_reconcile")
                world.advance(1000)
                world.script("floor_heat_reconcile")
                self.assertEqual(world.states(BOILER), "off")
                self.assertFalse(any(call[0] == "climate.set_hvac_mode" for call in world.calls))

    def test_shutdown_orders_boiler_then_pump_then_last_valve(self):
        world = World()
        room = ROOMS[0]
        world.set(BOILER, "heat")
        world.set(PUMP, "on")
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.hardware_calls(), [
            ("climate.set_hvac_mode", BOILER, {"hvac_mode": "off"}),
            ("switch.turn_off", PUMP, {}),
            ("switch.turn_off", room["valve_switch_entity"], {}),
        ])
        self.assertTrue(all(world.waits))

    def test_external_pump_run_on_keeps_last_water_path_open(self):
        world = World()
        room = ROOMS[0]
        for entity, value in ((BOILER, "heat"), (SIGNAL, "on"), (PUMP, "on")):
            world.set(entity, value)
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "off")
        self.assertEqual(world.states(PUMP), "on")
        self.assertEqual(world.states(room["valve_switch_entity"]), "on")
        world.set(SIGNAL, "off")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(PUMP), "off")
        self.assertEqual(world.states(room["valve_switch_entity"]), "off")

    def test_failed_stop_or_absent_readback_preserves_last_valve(self):
        for entity, action in ((BOILER, "climate.set_hvac_mode"), (PUMP, "switch.turn_off")):
            for failure_mode in ("failed_services", "missing_feedback"):
                with self.subTest(entity=entity, mode=failure_mode):
                    world = World()
                    room = ROOMS[0]
                    world.set(BOILER, "heat")
                    world.set(PUMP, "on")
                    world.set(room["valve_switch_entity"], "on", age=3600)
                    getattr(world, failure_mode).add((action, entity))
                    world.script("floor_heat_reconcile")
                    self.assertEqual(world.states(room["valve_switch_entity"]), "on")
                    self.assertIn(False, world.waits)

    def test_boiler_recovers_without_demand_transition(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(BOILER, "unavailable")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "unavailable")
        world.set(BOILER, "off")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "heat")

    def test_pump_recovers_without_signal_transition(self):
        world = World()
        world.set(ROOMS[0]["valve_switch_entity"], "on", age=3600)
        world.set(SIGNAL, "on")
        world.set(PUMP, "unavailable")
        world.script("floor_heat_sync_pump")
        self.assertEqual(world.hardware_calls(), [])
        world.set(PUMP, "off")
        world.script("floor_heat_sync_pump")
        self.assertEqual(world.states(PUMP), "on")

    def test_pump_precoordination_does_not_cycle_a_running_boiler(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(BOILER, "heat")
        world.set(SIGNAL, "on")
        world.script("floor_heat_reconcile")
        self.assertEqual(world.hardware_calls(), [("switch.turn_on", PUMP, {})])
        self.assertEqual(world.states(BOILER), "heat")

    def test_failed_pump_start_stops_boiler_and_preserves_path(self):
        world = World()
        room = ROOMS[0]
        world.set(room["heat_demand_entity"], "on")
        world.set(room["valve_switch_entity"], "on", age=3600)
        world.set(BOILER, "heat")
        world.set(SIGNAL, "on")
        world.missing_feedback.add(("switch.turn_on", PUMP))
        world.script("floor_heat_reconcile")
        self.assertEqual(world.states(BOILER), "off")
        self.assertEqual(world.states(room["valve_switch_entity"]), "on")
        boiler_commands = [call[2]["hvac_mode"] for call in world.calls if call[0] == "climate.set_hvac_mode"]
        self.assertEqual(boiler_commands, ["off"])

    def test_pump_precoordination_disallows_stop_but_allows_start(self):
        world = World()
        world.set(PUMP, "on")
        world.script("floor_heat_sync_pump", allow_stop=False)
        self.assertEqual(world.hardware_calls(), [])
        world.set(PUMP, "off")
        world.set(SIGNAL, "on")
        world.set(ROOMS[0]["valve_switch_entity"], "on", age=3600)
        world.script("floor_heat_sync_pump", allow_stop=False)
        self.assertEqual(world.hardware_calls(), [("switch.turn_on", PUMP, {})])

    def test_master_off_prevents_all_automatic_commands(self):
        world = World()
        world.set(MASTER, "off")
        world.set(ROOMS[0]["heat_demand_entity"], "on")
        world.set(SIGNAL, "on")
        world.script("floor_heat_reconcile")
        world.script("floor_heat_sync_pump")
        world.evaluate(ROOMS[0])
        self.assertEqual(world.calls, [])


class ConfigurationTests(unittest.TestCase):
    def test_duplicate_preset_writer_is_removed(self):
        for automation in PACKAGE["automation"]:
            text = yaml.safe_dump(automation)
            self.assertNotIn("preset", text)

    def test_user_values_restore_and_obsolete_snapshots_are_removed(self):
        for domain in ("input_boolean", "input_number", "input_select", "input_datetime"):
            for name, config in PACKAGE.get(domain, {}).items():
                self.assertIsNone(re.search(r"_temp_(10|30)m$", name))
                self.assertNotIn("initial", config, f"{domain}.{name}")
        self.assertFalse(any('snapshot' in a['id'] for a in PACKAGE['automation']))

    def test_all_sixteen_slopes_preserve_unknown_and_use_model_attributes(self):
        tested = []
        for room in ROOMS:
            for minutes in (10, 30):
                with self.subTest(room=room_key(room), minutes=minutes):
                    world = World()
                    model = f"sensor.floor_heat_{room_key(room)}_model"
                    entity = f"sensor.floor_heat_{room_key(room)}_slope_{minutes}m"
                    world.set(model, 'unavailable')
                    self.assertIsNone(world.template(entity))
                    world.set(model, 22.25, attributes={f'slope_{minutes}m': 0.0123})
                    self.assertAlmostEqual(float(world.template(entity)), 0.0123)
                    tested.append(entity)
        self.assertEqual(len(set(tested)), 16)

    def test_models_match_each_rooms_sensor_and_valve(self):
        self.assertEqual(len(PACKAGE['sensor']), 8)
        models = {m['name']: m for m in PACKAGE['sensor']}
        for room in ROOMS:
            model = models[f'floor_heat_{room_key(room)}_model']
            self.assertEqual(model['temperature_sensor'], room['temperature_sensor'])
            self.assertEqual(model['valve_switch_entity'], room['valve_switch_entity'])
            self.assertEqual(model['boiler_entity'], BOILER)
            self.assertEqual(model['pump_entity'], PUMP)
            self.assertEqual(model['pump_signal_entity'], SIGNAL)

    def test_unknown_forecast_cannot_turn_into_zero_or_create_demand(self):
        for room in ROOMS:
            world = World()
            world.set(room['temperature_sensor'], 18)
            world.set(room['target_temperature_entity'], 24)
            model = f'sensor.floor_heat_{room_key(room)}_model'
            world.set(model, 'unavailable', attributes={'input_valid': False})
            self.assertIsNone(world.template(room['predicted_temperature_entity']))
            world.set(room['predicted_temperature_entity'], 'unavailable')
            self.assertFalse(truth(world.template(room['heat_demand_entity'], previous='on')))

    def test_forecast_bridge_does_not_add_a_second_residual_bias(self):
        for room in ROOMS:
            world = World()
            model = f'sensor.floor_heat_{room_key(room)}_model'
            world.set(model, 22.2, attributes={'input_valid': True})
            world.set(PUMP, 'on')
            world.set(SIGNAL, 'on')
            world.set(room['valve_switch_entity'], 'on')
            self.assertAlmostEqual(float(world.template(room['predicted_temperature_entity'])), 22.2)

    def test_reconciliation_has_start_periodic_and_device_recovery_triggers(self):
        automation = next(a for a in PACKAGE["automation"] if a["id"] == "floor_heat_reconcile")
        triggers = automation["trigger"]
        self.assertTrue(any(t.get("trigger") == "homeassistant" and t.get("event") == "start" for t in triggers))
        self.assertTrue(any(t.get("trigger") == "time_pattern" and t.get("seconds") == "/30" for t in triggers))
        watched = {entity for trigger in triggers if trigger.get("trigger") == "state" for entity in trigger["entity_id"]}
        self.assertTrue({BOILER, PUMP, SIGNAL, MASTER}.issubset(watched))
        for room in ROOMS:
            for field in ("enabled_entity", "target_temperature_entity", "valve_switch_entity", "sensor_valid_entity"):
                self.assertIn(room[field], watched)
            self.assertIn(closing_flag(room), watched)

    def test_every_room_has_a_restorable_pending_close_helper(self):
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                key = closing_flag(room).split(".", 1)[1]
                self.assertIn(key, PACKAGE["input_boolean"])
                self.assertNotIn("initial", PACKAGE["input_boolean"][key])

    def test_demand_templates_are_state_based_for_immediate_setting_changes(self):
        demand_entities = {room["heat_demand_entity"].split(".", 1)[1] for room in ROOMS}
        groups = [group for group in PACKAGE["template"]
                  if any(entity["name"] in demand_entities for entity in group.get("binary_sensor", []))]
        self.assertTrue(groups)
        for group in groups:
            self.assertNotIn("trigger", group)
            self.assertNotIn("triggers", group)


if __name__ == "__main__":
    unittest.main()
