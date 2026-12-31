"""Archive setup remains optional and cannot prevent the climate platform loading."""
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import voluptuous as vol

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'custom_components/floor_heat_proxy'
SPEC = importlib.util.spec_from_file_location('archive_setup_test', PACKAGE / '__init__.py',
                                             submodule_search_locations=[str(PACKAGE)])
SETUP = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SETUP
SPEC.loader.exec_module(SETUP)


class Archive:
    def __init__(self, hass, **kwargs):
        self.kwargs = kwargs
        self.async_start = AsyncMock()
        self.async_stop = AsyncMock()

    def status(self):
        return {'enabled': True, 'written': 3}


class SetupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.listeners = {}
        self.shutdown_jobs = []
        self.services = {}
        self.hass = SimpleNamespace(data={}, is_running=False)
        self.hass.bus = SimpleNamespace(async_listen_once=lambda e, cb: self.listeners.setdefault(e, cb))
        self.hass.services = SimpleNamespace(async_register=lambda d, s, cb, **kw: self.services.update({(d, s): (cb, kw)}))
        self.hass.async_add_shutdown_job = lambda job: self.shutdown_jobs.append(job)
        self.modules = {name: ModuleType(name) for name in ('homeassistant.const', 'homeassistant.core',
                                                          'archive_setup_test.telemetry')}
        self.modules['homeassistant.const'].EVENT_HOMEASSISTANT_STARTED = 'started'
        self.modules['homeassistant.const'].EVENT_HOMEASSISTANT_STOP = 'stop'
        self.modules['homeassistant.core'].SupportsResponse = SimpleNamespace(ONLY='only')
        self.modules['homeassistant.core'].HassJob = lambda func: SimpleNamespace(target=func)
        self.modules['archive_setup_test.telemetry'].ThermalArchive = Archive

    async def setup_archive(self, config):
        with patch.dict(sys.modules, self.modules):
            return await SETUP.async_setup(self.hass, SETUP.CONFIG_SCHEMA(config))

    async def test_disabled_by_default_without_lifecycle_listeners(self):
        self.assertTrue(await self.setup_archive({}))
        self.assertFalse(self.listeners)
        self.assertFalse(self.shutdown_jobs)
        result = await self.services[('floor_heat_proxy', 'archive_status')][0](None)
        self.assertFalse(result['requested'])
        self.assertFalse(result['enabled'])

    async def test_helpers_are_scoped_and_platform_setup_precedes_start(self):
        config = {'floor_heat_proxy': {'telemetry': {'enabled': True}},
                  'input_number': {'floor_heat_horizon': {}, 'unrelated': {}},
                  'input_boolean': {'floor_heat_room_closing': {}}}
        self.assertTrue(await self.setup_archive(config))
        archive = self.hass.data['floor_heat_proxy']['archive']
        self.assertEqual(archive.kwargs['helper_entities'], ['input_boolean.floor_heat_room_closing',
                                                           'input_number.floor_heat_horizon'])
        self.assertEqual(archive.kwargs['retention_days'], 30)
        self.assertEqual(archive.kwargs['max_daily_bytes'], 128 * 1024 * 1024)
        self.assertIsNone(archive.kwargs['outdoor_temperature_entity'])
        archive.async_start.assert_not_awaited()
        await self.listeners['started'](None)
        archive.async_start.assert_awaited_once()
        await self.listeners['stop'](None)
        archive.async_stop.assert_awaited_once()

    async def test_configured_outdoor_sensor_is_passed_to_archive(self):
        entity_id = 'sensor.wo_de_jia_wen_du'
        await self.setup_archive({'floor_heat_proxy': {'telemetry': {
            'enabled': True, 'outdoor_temperature_entity': entity_id}}})
        archive = self.hass.data['floor_heat_proxy']['archive']
        self.assertEqual(archive.kwargs['outdoor_temperature_entity'], entity_id)

    async def test_pre_cancel_shutdown_job_accepts_no_event_argument(self):
        await self.setup_archive({'floor_heat_proxy': {'telemetry': {'enabled': True}}})
        self.assertEqual(len(self.shutdown_jobs), 1)
        archive = self.hass.data['floor_heat_proxy']['archive']
        await self.shutdown_jobs[0].target()
        archive.async_stop.assert_awaited_once()
        # The real manager is idempotent if HA later fires the STOP fallback.
        await self.listeners['stop'](None)
        self.assertEqual(archive.async_stop.await_count, 2)

    async def test_hot_setup_starts_immediately_and_duplicate_setup_is_noop(self):
        self.hass.is_running = True
        config = {'floor_heat_proxy': {'telemetry': {'enabled': True}}}
        self.assertTrue(await self.setup_archive(config))
        archive = self.hass.data['floor_heat_proxy']['archive']
        archive.async_start.assert_awaited_once()
        self.assertTrue(await self.setup_archive(config))
        self.assertIs(self.hass.data['floor_heat_proxy']['archive'], archive)
        archive.async_start.assert_awaited_once()

    async def test_archive_initialization_failure_does_not_fail_integration(self):
        def fail(*args, **kwargs):
            raise OSError('test disk failure')
        self.modules['archive_setup_test.telemetry'].ThermalArchive = fail
        with self.assertLogs('archive_setup_test', level='ERROR'):
            self.assertTrue(await self.setup_archive({'floor_heat_proxy': {'telemetry': {'enabled': True}}}))
        result = await self.services[('floor_heat_proxy', 'archive_status')][0](None)
        self.assertIn('disk failure', result['setup_error'])
        self.assertEqual(self.services[('floor_heat_proxy', 'archive_status')][1]['supports_response'], 'only')

    async def test_archive_start_and_stop_errors_do_not_escape(self):
        await self.setup_archive({'floor_heat_proxy': {'telemetry': {'enabled': True}}})
        archive = self.hass.data['floor_heat_proxy']['archive']
        archive.async_start.side_effect = OSError('start failed')
        archive.async_stop.side_effect = OSError('stop failed')
        with self.assertLogs('archive_setup_test', level='ERROR'):
            await self.listeners['started'](None)
            await self.listeners['stop'](None)
        self.assertEqual(self.hass.data['floor_heat_proxy']['archive_error'], 'stop failed')

    def test_schema_rejects_unsafe_or_mistyped_limits(self):
        for key, values in {'retention_days': [0, 366, True, 1.5],
                            'sample_interval_seconds': [0, 29, 3601],
                            'max_daily_mib': [0, 257, -1]}.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(vol.Invalid):
                    SETUP.CONFIG_SCHEMA({'floor_heat_proxy': {'telemetry': {key: value}}})

    async def test_device_command_returns_only_remaining_five_second_budget(self):
        await self.setup_archive({})
        self.hass.services.async_call = AsyncMock()
        handler, options = self.services['floor_heat_proxy', 'device_command']
        self.assertEqual(options['supports_response'], 'only')
        call = SimpleNamespace(data={'entity_id': 'switch.valve', 'command': 'off'}, context=None)
        with patch.object(SETUP, 'monotonic', side_effect=[100, 103.5]):
            result = await handler(call)
        self.assertEqual(result, {'feedback_timeout': 1.5})
        with patch.object(SETUP, 'monotonic', side_effect=[100, 106]):
            result = await handler(call)
        self.assertEqual(result, {'feedback_timeout': 0})

    async def test_pending_call_cannot_be_reported_as_confirmed_success(self):
        await self.setup_archive({})
        command_result = self.services['floor_heat_proxy', 'command_result'][0]
        calls = []
        data = self.hass.data['floor_heat_proxy']
        data['command_failures'].report = lambda *args: calls.append(args)
        data['commands'].pending['switch.valve'] = SimpleNamespace(done=lambda: False)
        await command_result(SimpleNamespace(data={'entity_id': 'switch.valve', 'success': True}))
        self.assertEqual(calls, [('switch.valve', False)])

    def test_archive_version_matches_manifest(self):
        manifest = json.loads((PACKAGE / 'manifest.json').read_text())
        self.assertEqual(SETUP.INTEGRATION_VERSION, manifest['version'])

    def test_outdoor_sensor_configuration_is_optional(self):
        options = SETUP.CONFIG_SCHEMA({})['floor_heat_proxy']['telemetry']
        self.assertNotIn('outdoor_temperature_entity', options)

    def test_schema_rejects_weather_and_invalid_outdoor_entity_ids(self):
        for value in ('weather.home', 'climate.outdoor', 'sensor.', 'sensor.a.b',
                      'sensor.Outdoor', 'sensor.outdoor temperature', 'sensor.outdoor\n',
                      ' sensor.outdoor', '', None, True, 42, ['sensor.outdoor']):
            with self.subTest(value=value), self.assertRaises(vol.Invalid):
                SETUP.CONFIG_SCHEMA({'floor_heat_proxy': {'telemetry': {
                    'outdoor_temperature_entity': value}}})


if __name__ == '__main__':
    unittest.main()
