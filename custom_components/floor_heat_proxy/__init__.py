"""Floor Heat Proxy integration."""

from __future__ import annotations

import logging
import re
from time import monotonic
import voluptuous as vol

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
INTEGRATION_VERSION = "0.5.1"


def _bounded_integer(low, high):
    def validate(value):
        if type(value) is not int or not low <= value <= high:
            raise vol.Invalid(f"must be an integer between {low} and {high}")
        return value
    return validate


def _sensor_entity_id(value):
    """Require a numeric sensor source rather than a weather entity's attributes."""
    if not isinstance(value, str) or re.fullmatch(r"sensor\.[a-z0-9_]+", value) is None:
        raise vol.Invalid("must be a sensor entity ID")
    return value


CONFIG_SCHEMA = vol.Schema(
    {vol.Optional(DOMAIN, default={}): vol.Schema({
        vol.Optional("telemetry", default={}): vol.Schema({
            vol.Optional("enabled", default=False): vol.Boolean(),
            vol.Optional("retention_days", default=30): _bounded_integer(1, 365),
            vol.Optional("sample_interval_seconds", default=60): _bounded_integer(30, 3600),
            vol.Optional("max_daily_mib", default=128): _bounded_integer(1, 256),
            vol.Optional("outdoor_temperature_entity"): _sensor_entity_id,
        }),
    })}, extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass, config):
    """Optionally archive observations; archive failures never control heating."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
    from homeassistant.core import HassJob, SupportsResponse

    data = hass.data.setdefault(DOMAIN, {})
    if data.get("archive_setup_complete"):
        return True
    data["archive_setup_complete"] = True
    from .commands import BoundedCommands, DeviceFailures
    commands = data["commands"] = BoundedCommands(hass)

    def resolve_device(entity_id):
        from homeassistant.helpers import entity_registry, device_registry
        entity = entity_registry.async_get(hass).async_get(entity_id)
        device_id = entity.device_id if entity is not None else None
        device = device_registry.async_get(hass).async_get(device_id) if device_id else None
        return (device_id or entity_id,
                (device.name_by_user or device.name or entity_id) if device else entity_id)

    def notify(notification_id, title, message):
        from homeassistant.components import persistent_notification
        persistent_notification.async_create(hass, message, title, notification_id)

    def dismiss(notification_id):
        from homeassistant.components import persistent_notification
        persistent_notification.async_dismiss(hass, notification_id)

    failures = data["command_failures"] = DeviceFailures(resolve_device, notify, dismiss)

    async def device_command(call):
        deadline = monotonic() + commands.timeout
        await commands.execute(call.data["entity_id"], call.data["command"], call.context)
        # The service call and subsequent feedback wait share one five-second budget.
        return {"feedback_timeout": max(0, deadline - monotonic())}

    async def command_result(call):
        entity = call.data["entity_id"]
        pending = commands.pending.get(entity)
        success = call.data["success"] and (pending is None or pending.done())
        failures.report(entity, success)

    hass.services.async_register(
        DOMAIN, "command_result", command_result,
        schema=vol.Schema({
            vol.Required("entity_id"): vol.Match(r"^(switch|climate)\.[a-z0-9_]+$"),
            vol.Required("success"): vol.Boolean(),
        }),
    )

    hass.services.async_register(
        DOMAIN, "device_command", device_command,
        schema=vol.Schema({
            vol.Required("entity_id"): vol.Match(r"^(switch|climate)\.[a-z0-9_]+$"),
            vol.Required("command"): vol.In(["on", "off", "heat"]),
        }), supports_response=SupportsResponse.ONLY,
    )
    options = config.get(DOMAIN, {}).get("telemetry", {})
    data["archive_requested"] = options.get("enabled", False)

    if data["archive_requested"]:
        try:
            from .telemetry import ThermalArchive

            helpers = sorted(
                f"{domain}.{key}"
                for domain in ("input_number", "input_boolean", "input_select", "input_datetime")
                for key in config.get(domain, {})
                if key.startswith("floor_heat_")
            )
            archive = data["archive"] = ThermalArchive(
                hass,
                retention_days=options.get("retention_days", 30),
                sample_interval_seconds=options.get("sample_interval_seconds", 60),
                max_daily_bytes=options.get("max_daily_mib", 128) * 1024 * 1024,
                helper_entities=helpers,
                outdoor_temperature_entity=options.get("outdoor_temperature_entity"),
                integration_version=INTEGRATION_VERSION,
            )

            async def start_archive(_event=None):
                try:
                    await archive.async_start()
                except Exception as err:  # A logger must not break climate setup.
                    data["archive_error"] = str(err)
                    _LOGGER.exception("Could not start floor heating archive")

            async def stop_archive(_event=None):
                try:
                    await archive.async_stop()
                except Exception as err:
                    data["archive_error"] = str(err)
                    _LOGGER.exception("Could not stop floor heating archive cleanly")

            if hass.is_running:
                await start_archive()
            else:
                hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start_archive)
            # HA cancels background tasks before the STOP event. Drain in
            # shutdown stage 1 while the worker is still alive; STOP is a
            # harmless fallback because the manager stops idempotently.
            hass.async_add_shutdown_job(HassJob(stop_archive))
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_archive)
        except Exception as err:
            data["archive_error"] = str(err)
            _LOGGER.exception("Could not initialize floor heating archive")

    async def archive_status(_call):
        archive = data.get("archive")
        status = archive.status() if archive is not None else {"enabled": False}
        return {**status, "requested": data["archive_requested"],
                "setup_error": data.get("archive_error")}

    hass.services.async_register(
        DOMAIN, "archive_status", archive_status,
        schema=vol.Schema({}), supports_response=SupportsResponse.ONLY,
    )
    return True

