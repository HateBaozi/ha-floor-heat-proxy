"""Exercise private Store recovery through the thermal sensor's real startup path."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from test_thermal_sensor import BASE_TIME, CONFIG, FakeHass, FakeStore, SENSOR, STORE_KEY, State


MODEL = CONFIG["unique_id"]
INBOX = f"floor_heat_proxy.lag_backfill.{MODEL}"
NOW = BASE_TIME.timestamp()


def sample(index, *, low=3.0, high=15.0):
    opened = NOW - (20 - index) * 3600
    return dict(opened_at=opened, confirmed_at=opened + (high + 20) * 60,
                lower_minutes=low, upper_minutes=high, lag_minutes=(low + high) / 2,
                outdoor=None)


class LagBackfillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = FakeHass()
        self.cfg = dict(CONFIG, response_lag_minutes=60,
                        target_temperature_entity="input_number.target")
        self.hass.states["input_number.target"] = State("22.0")
        self.addCleanup(patch.stopall)
        patch.object(SENSOR.dt_util, "utcnow", lambda: BASE_TIME).start()
        thermal = SENSOR.ThermalModel()
        thermal.update(NOW - 10, 21, True)
        self.stored = dict(thermal.export_state(), last_heated_close=[NOW - 80, 21, 22],
                           response_lag={"version": 1, "samples": [sample(4), sample(9)]})
        self.hass.storage[STORE_KEY] = deepcopy(self.stored)

    def stage(self, *samples, model=MODEL):
        self.hass.storage[INBOX] = {"model": model, "samples": deepcopy(list(samples))}

    async def boot(self):
        entity = SENSOR.FloorHeatThermalSensor(self.hass, self.cfg)
        await entity.async_added_to_hass()
        return entity

    async def test_keeps_live_samples_and_other_model_fields_and_repeated_import_is_a_noop(self):
        original = self.stored["response_lag"]["samples"][0]
        replay = dict(original, opened_at=original["opened_at"] - .0007,
                      confirmed_at=original["confirmed_at"] + 8.4)
        self.stage(sample(2), replay, sample(7))
        entity = await self.boot()
        expected = dict(self.stored, response_lag={
            "version": 1, "samples": [sample(2), sample(4), sample(7), sample(9)]})
        self.assertEqual(self.hass.storage[STORE_KEY], expected)
        self.assertEqual(entity._phase_model.lag.export_state(), expected["response_lag"])
        self.assertEqual(entity.extra_state_attributes["phase_forecast"]["lag_samples"], 4)
        self.assertNotIn(INBOX, self.hass.storage)
        self.stage(sample(2), replay, sample(7))
        restarted = await self.boot()
        self.assertFalse(restarted._store.save_calls)
        self.assertEqual(self.hass.storage[STORE_KEY], expected)
        self.assertNotIn(INBOX, self.hass.storage)

    async def test_invalid_batch_conflict_overlap_or_wrong_room_never_partially_imports(self):
        for entries, model in [([sample(2), sample(4, high=18)], MODEL),
                               ([sample(3), dict(sample(4), opened_at=sample(3)["opened_at"] + 2)], MODEL),
                               ([sample(2), dict(sample(7), lag_minutes=40)], MODEL),
                               ([sample(7), sample(2)], MODEL),
                               ([sample(2)], "different_room")]:
            with self.subTest(entries=entries, model=model):
                self.stage(*entries, model=model)
                with self.assertLogs(level="ERROR"):
                    entity = await self.boot()
                self.assertFalse(entity._store.save_calls)
                self.assertEqual(entity._phase_model.lag.export_state(), self.stored["response_lag"])
                self.assertEqual(self.hass.storage[STORE_KEY], self.stored)
                self.assertIn(INBOX, self.hass.storage)

    async def test_only_seven_most_recent_observations_survive(self):
        self.hass.storage[STORE_KEY]["response_lag"]["samples"] = [sample(i) for i in (1,3,5,7,9,11)]
        self.stage(sample(2), sample(4), sample(6), sample(8))
        entity = await self.boot()
        self.assertEqual(entity._phase_model.lag.export_state()["samples"],
                         [sample(i) for i in (4,5,6,7,8,9,11)])
        self.assertNotIn(INBOX, self.hass.storage)

    async def test_missing_model_or_invalid_thermal_or_lag_state_keeps_inbox(self):
        for model in (None, dict(self.stored, residual=1e9), dict(self.stored, response_lag={"version": 5})):
            with self.subTest(model=model):
                self.hass.storage[STORE_KEY] = deepcopy(model)
                self.stage(sample(2))
                with patch("logging.Logger._log"):
                    entity = await self.boot()
                self.assertFalse(entity._store.save_calls)
                self.assertIn(INBOX, self.hass.storage)
                self.assertEqual(self.hass.storage[STORE_KEY], model)

    async def test_deferred_write_cannot_acknowledge_the_inbox_from_memory(self):
        self.stage(sample(2))
        async def deferred_save(store, data):
            store.deferred = deepcopy(data)
        original_load = FakeStore.async_load
        async def load(store):
            if hasattr(store, "deferred"):
                return deepcopy(store.deferred)
            return await original_load(store)
        with patch.object(FakeStore, "async_save", deferred_save), patch.object(FakeStore, "async_load", load):
            with self.assertLogs(level="ERROR"):
                entity = await self.boot()
        self.assertEqual(self.hass.storage[STORE_KEY], self.stored)
        self.assertEqual(entity._phase_model.lag.export_state(), self.stored["response_lag"])
        self.assertIn(INBOX, self.hass.storage)
        self.assertEqual((await self.boot())._phase_model.lag.count(NOW),3)
        self.assertNotIn(INBOX, self.hass.storage)

    async def test_retry_after_cleanup_failure_preserves_committed_model(self):
        self.stage(sample(2))
        async def fail_remove(store):
            raise OSError("storage unavailable")
        with patch.object(FakeStore, "async_remove", fail_remove), self.assertLogs(level="ERROR"):
            entity = await self.boot()
        self.assertEqual(entity._phase_model.lag.count(NOW),3)
        self.assertIn(INBOX, self.hass.storage)
        previous = deepcopy(self.hass.storage[STORE_KEY])
        entity = await self.boot()
        self.assertFalse(entity._store.save_calls)
        self.assertNotIn(INBOX, self.hass.storage)
        self.assertEqual(self.hass.storage[STORE_KEY], previous)
