"""Real asynchronous regression for hung hardware calls and cancellation."""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

spec = importlib.util.spec_from_file_location('commands_test', Path(__file__).resolve().parents[1] / 'custom_components/floor_heat_proxy/commands.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_hung_childrens_valve_does_not_block_boiler_shutdown(self):
        calls = []
        async def call(domain, service, data, **kwargs):
            calls.append((domain, service, data))
            if domain == 'switch':
                await asyncio.Event().wait()
        commands = module.BoundedCommands(SimpleNamespace(services=SimpleNamespace(async_call=call)), timeout=.01)
        self.assertFalse(await asyncio.wait_for(commands.execute('switch.child', 'off'), .2))
        self.assertTrue(await commands.execute('climate.boiler', 'off'))
        self.assertEqual(calls[-1][2]['hvac_mode'], 'off')

    async def test_cancellation_resistant_call_is_bounded_and_not_duplicated(self):
        release = asyncio.Event()
        calls = []
        async def call(*args, **kwargs):
            calls.append(args)
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
        commands = module.BoundedCommands(SimpleNamespace(services=SimpleNamespace(async_call=call)), timeout=.01)
        self.assertFalse(await asyncio.wait_for(commands.execute('switch.room', 'on'), .2))
        await asyncio.sleep(0)
        self.assertFalse(await commands.execute('switch.room', 'off'))
        self.assertEqual(len(calls), 1)
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertTrue(await commands.execute('switch.room', 'off'))

    async def test_failure_returns_without_blocking_next_command(self):
        async def call(*args, **kwargs):
            raise RuntimeError('offline')
        commands = module.BoundedCommands(SimpleNamespace(services=SimpleNamespace(async_call=call)))
        self.assertFalse(await commands.execute('climate.boiler', 'off'))
        with self.assertRaises(ValueError):
            await commands.execute('switch.room', 'heat')

    async def test_timeout_cancels_and_next_cycle_retries(self):
        calls = []
        async def call(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                await asyncio.Event().wait()
        commands = module.BoundedCommands(SimpleNamespace(services=SimpleNamespace(async_call=call)), timeout=.01)
        self.assertFalse(await commands.execute('switch.room', 'off'))
        await asyncio.sleep(0)
        self.assertTrue(await commands.execute('switch.room', 'off'))
        self.assertEqual(len(calls), 2)

    async def test_default_budget_is_five_seconds(self):
        self.assertEqual(module.BoundedCommands(None).timeout, 5)


class DeviceFailureTests(unittest.TestCase):
    def setUp(self):
        self.notifications = []
        self.dismissed = []
        self.counter = module.DeviceFailures(
            lambda e: ('upstairs' if e.startswith('switch.up') else e, '分水器'),
            lambda *args: self.notifications.append(args), self.dismissed.append)

    def test_fourth_failure_notifies_once_and_retries_are_not_limited(self):
        for _ in range(3):
            self.counter.report('switch.up1', False)
        self.assertFalse(self.notifications)
        self.counter.report('switch.up1', False)
        self.assertEqual(len(self.notifications), 1)
        for _ in range(6):
            self.counter.report('switch.up1', False)
        self.assertEqual(len(self.notifications), 1)
        self.assertEqual(self.counter.failures['upstairs']['switch.up1'], 10)

    def test_four_channels_share_device_counter_and_notification(self):
        for channel in range(4):
            self.counter.report(f'switch.up{channel}', False)
        self.assertEqual(len(self.notifications), 1)
        self.assertEqual(self.notifications[0][0], 'floor_heat_device_upstairs')
        self.counter.report('switch.up0', True)
        self.assertFalse(self.dismissed)  # Other failed channels still unresolved.
        for channel in range(1, 4):
            self.counter.report(f'switch.up{channel}', True)
        self.assertEqual(self.dismissed, ['floor_heat_device_upstairs'])
        self.assertFalse(self.counter.failures)

    def test_other_device_success_does_not_reset_failures(self):
        for _ in range(3):
            self.counter.report('switch.up1', False)
        self.counter.report('climate.boiler', True)
        self.counter.report('switch.up1', False)
        self.assertEqual(len(self.notifications), 1)

    def test_recovered_channel_starts_new_failure_streak(self):
        for _ in range(4):
            self.counter.report('switch.up1', False)
        self.counter.report('switch.up1', True)
        self.assertNotIn('upstairs', self.counter.alerted)
        for _ in range(3):
            self.counter.report('switch.up1', False)
        self.assertEqual(len(self.notifications), 1)
        self.counter.report('switch.up1', False)
        self.assertEqual(len(self.notifications), 2)
