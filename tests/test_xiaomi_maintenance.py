from unittest.mock import AsyncMock
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
import importlib.util

spec = importlib.util.spec_from_file_location("flow", Path(__file__).parents[1] / "custom_components/xiaomi_maintenance/flow.py")
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)


class Manager:
    def __init__(self, removed=0):
        self.removed = removed
        self.calls = []
        self.aborted = False

    def async_progress_by_handler(self, handler):
        return []

    async def async_init(self, handler):
        return self.step("config_options")

    def step(self, name):
        return dict(type="form", step_id=name, flow_id="test",
                    data_schema=lambda changes: {"home_infos": ["a"], **changes},
                    description_placeholders=dict(local_count="112", devices_add=0, devices_remove=self.removed))

    async def async_configure(self, flow_id, user_input):
        self.calls.append(user_input)
        if len(self.calls) == 1:
            return self.step("homes_select")
        if len(self.calls) == 2:
            return self.step("config_confirm")
        return {"type": "create_entry"}

    def async_abort(self, flow_id):
        self.aborted = True


class TestMaintenance(IsolatedAsyncioTestCase):
    entry = SimpleNamespace(entry_id="demo", data={"home_selected": {"a": {}}})

    async def test_confirm(self):
        manager = Manager()
        result = await flow.refresh(manager, self.entry, True, AsyncMock(return_value=True))
        self.assertTrue(result["committed"])
        self.assertTrue(manager.calls[-1]["confirm"])
        self.assertFalse(manager.aborted)

    async def test_abort(self):
        for removed, ready in [(1, True), (0, False)]:
            manager = Manager(removed)
            with self.assertRaises(ValueError):
                await flow.refresh(manager, self.entry, True, AsyncMock(return_value=ready))
            self.assertTrue(manager.aborted)
            self.assertEqual(len(manager.calls), 2)


guard_spec = importlib.util.spec_from_file_location("guard", spec.origin.replace("flow.py", "guard.py"))
guard = importlib.util.module_from_spec(guard_spec)
guard_spec.loader.exec_module(guard)


class TestGuard(IsolatedAsyncioTestCase):
    def setUp(self):
        self.targets = [f"sensor.t{i}" for i in range(8)] + [f"switch.v{i}" for i in range(9)]
        self.registry = {k: SimpleNamespace(platform="xiaomi_home", config_entry_id="one",
                                           disabled_by=None, unique_id=k) for k in self.targets}
        self.gate = guard.Gate()
        self.result = dict(committed=False, count=112, removed=0)
        self.key = ("v0.5.0", "one", guard.mapping(self.targets,"one",self.registry.get))

    def test_upgrade(self):
        self.assertFalse(self.gate.matches(self.key))
        self.gate.approve(self.key, self.key, self.result)
        self.assertTrue(self.gate.matches(self.key))
        self.assertFalse(self.gate.matches(("v0.6.0", *self.key[1:])))
        self.assertFalse(self.gate.matches(self.key))
        for versions in [("v1","v2",None), ("v1","v1","v2"), (None,None,None)]:
            with self.assertRaises(guard.Blocked):
                guard.check_versions(*versions)
        self.assertEqual(guard.check_versions("v1","v1","1"),"v1")

    def test_entity_registry(self):
        for field, val in [("disabled_by","user"), ("config_entry_id","other"), ("platform","other")]:
            changed = dict(self.registry)
            changed[self.targets[0]] = SimpleNamespace(**{**vars(changed[self.targets[0]]), field:val})
            with self.assertRaises(guard.Blocked):
                guard.mapping(self.targets,"one",changed.get)
        self.registry.pop(self.targets[-1])
        with self.assertRaises(guard.Blocked):
            guard.mapping(self.targets,"one",self.registry.get)

    def test_sensor_sanity(self):
        values = {k: "21.3" if k.startswith("sensor.") else "off" for k in self.targets}
        guard.check_states(self.targets, values.get)
        for index, val in [(0,"nan"),(0,None),(0,"unknown"),(-1,"unavailable")]:
            with self.assertRaises(guard.Blocked):
                guard.check_states(self.targets, {**values,self.targets[index]:val}.get)

    def test_reject_bad_preview(self):
        for key, change in [(self.key,dict(removed=1)), (self.key,dict(committed=True)), ("other",{})]:
            with self.assertRaises(guard.Blocked):
                self.gate.approve(self.key,key,{**self.result, **change})
            self.assertFalse(self.gate.matches(self.key))

    async def test_version_race(self):
        manager = Manager()
        self.gate.approve(self.key,self.key,self.result)
        async def ready():
            return self.gate.matches(("v0.6.0", *self.key[1:]))
        with self.assertRaises(ValueError):
            await flow.refresh(manager, TestMaintenance.entry, True, ready)
        self.assertTrue(manager.aborted)
        self.assertEqual(len(manager.calls),2)
