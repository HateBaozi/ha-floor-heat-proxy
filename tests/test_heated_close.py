"""Room demand and valve-feedback regressions for slab heat after shutoff."""

from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_thermal_sensor as thermal
from test_control import PACKAGE, ROOMS, World, room_key


class HeatedCloseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = thermal.BASE_TIME
        self.hass = thermal.FakeHass()
        self.config = {**thermal.CONFIG, "target_temperature_entity": "input_number.room_target"}
        self.hass.states["input_number.room_target"] = thermal.State("21.5", self.now)
        patcher = patch.object(thermal.SENSOR.dt_util, "utcnow", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.entity = thermal.SENSOR.FloorHeatThermalSensor(self.hass, self.config)
        await self.entity.async_added_to_hass()

    async def edge(self, key, value):
        entity = self.config[key]
        old = self.hass.states.get(entity)
        new = thermal.State(value, self.now)
        self.hass.states[entity] = new
        await self.entity._handle_state_change(SimpleNamespace(
            data={"entity_id": entity, "old_state": old, "new_state": new}
        ))

    @property
    def holding(self):
        return self.entity.extra_state_attributes["coasting_after_close"]

    async def heated_close(self):
        for key, value in (("valve_switch_entity", "on"), ("boiler_entity", "heat"),
                           ("pump_entity", "on"), ("pump_signal_entity", "on")):
            await self.edge(key, value)
        self.now += timedelta(minutes=1)
        await self.edge("boiler_entity", "off")
        self.now += timedelta(minutes=1)
        await self.edge("valve_switch_entity", "off")

    async def test_stale_reading_does_not_restart_until_hour_expires(self):
        await self.heated_close()
        self.assertTrue(self.holding)
        self.now += timedelta(minutes=15)
        await self.hass.tick(self.now)
        self.assertTrue(self.holding)
        self.now += timedelta(minutes=45)
        await self.hass.tick(self.now)
        self.assertFalse(self.holding)

    async def test_drop_and_target_change_each_release_and_clear_the_hold(self):
        await self.heated_close()
        await self.edge("temperature_sensor", "20.9")
        self.assertFalse(self.holding)
        await self.edge("temperature_sensor", "21.0")
        self.assertFalse(self.holding)
        await self.heated_close()
        self.assertTrue(self.holding)
        await self.edge("target_temperature_entity", "21.4")
        self.assertFalse(self.holding)
        await self.edge("target_temperature_entity", "21.5")
        self.assertFalse(self.holding)

    async def test_manual_unheated_close_and_deep_deficit_do_not_hold(self):
        await self.edge("valve_switch_entity", "on")
        await self.edge("valve_switch_entity", "off")
        self.assertFalse(self.holding)
        await self.edge("target_temperature_entity", "21.6")
        await self.heated_close()
        self.assertFalse(self.holding)

    async def test_real_close_restores_and_device_recovery_does_not_fabricate_one(self):
        await self.heated_close()
        await self.entity.async_will_remove_from_hass()
        self.now += timedelta(minutes=20)
        self.entity = thermal.SENSOR.FloorHeatThermalSensor(self.hass, self.config)
        await self.entity.async_added_to_hass()
        self.assertTrue(self.holding)
        self.now += timedelta(minutes=41)
        await self.hass.tick(self.now)
        await self.edge("valve_switch_entity", "unavailable")
        await self.edge("valve_switch_entity", "off")
        self.assertFalse(self.holding)


class RoomCoastDemandTests(unittest.TestCase):
    def test_matching_model_coast_blocks_new_demand_in_each_room(self):
        models = {sensor["name"]: sensor for sensor in PACKAGE["sensor"]}
        for room in ROOMS:
            with self.subTest(room=room_key(room)):
                world = World()
                model_name = f"floor_heat_{room_key(room)}_model"
                self.assertEqual(models[model_name]["target_temperature_entity"],
                                 room["target_temperature_entity"])
                demand = room["heat_demand_entity"]
                self.assertEqual(world.update_template(demand), "on")
                world.publish_phase(room, phase="off", observed=21.6, target=22, temperature=21.6, coasting=True)
                self.assertEqual(world.update_template(demand), "off")
                world.publish_phase(room, phase="off", observed=21.6, target=22, temperature=21.6, coasting=False)
                self.assertEqual(world.update_template(demand), "on")

    def test_master_honors_model_advance_stop_after_minimum_on(self):
        room = next(r for r in ROOMS if room_key(r) == "zhu_wo")
        for advance_stop, age, expected in ((True, 1199, "on"), (True, 1200, "off"),
                                             (False, 1200, "on")):
            with self.subTest(advance=advance_stop, age=age):
                world = World()
                world.set(room["temperature_sensor"], 21.7)
                world.set(room["valve_switch_entity"], "on", age=age)
                world.publish_phase(room, phase="on", observed=21.7, target=22,
                                    temperature=21.91, source="warming_fit",
                                    rate_c_per_hour=0.12, advance_stop=advance_stop)
                self.assertEqual(world.update_template(room["heat_demand_entity"], previous="on"), expected)
