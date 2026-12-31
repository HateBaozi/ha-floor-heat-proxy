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
        result = await flow.refresh(manager, self.entry, True, lambda: True)
        self.assertTrue(result["committed"])
        self.assertTrue(manager.calls[-1]["confirm"])
        self.assertFalse(manager.aborted)

    async def test_abort(self):
        for removed, ready in [(1, True), (0, False)]:
            manager = Manager(removed)
            with self.assertRaises(ValueError):
                await flow.refresh(manager, self.entry, True, lambda:ready)
            self.assertTrue(manager.aborted)
            self.assertEqual(len(manager.calls), 2)
