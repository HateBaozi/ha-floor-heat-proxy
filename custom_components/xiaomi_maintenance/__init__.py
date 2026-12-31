"""Only refresh the Xiaomi entry owning the configured sensor."""
import asyncio
import logging
import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from .flow import refresh

DOMAIN = "xiaomi_maintenance"
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({vol.Required("anchor"): cv.entity_id})}, extra=vol.ALLOW_EXTRA)
_LOGGER = logging.getLogger(__name__)


async def async_setup(hass, config):
    anchor = config[DOMAIN]["anchor"]
    lock = asyncio.Lock()

    async def update(call):
        if lock.locked():
            return {"ok": False, "reason": "busy"}
        async with lock:
            try:
                entity = er.async_get(hass).async_get(anchor)
                entry = hass.config_entries.async_get_entry(entity.config_entry_id)
                if not entry or entry.domain != "xiaomi_home" or entry.state is not ConfigEntryState.LOADED:
                    raise ValueError("Xiaomi Home is not ready")
                commit = not call.data.get("preview", True)
                def ready():
                    if call.data.get("require_idle") and not all(hass.states.is_state(k,"off") for k in (
                        "binary_sensor.floor_heat_any_demand", "binary_sensor.floor_heat_any_valve_on",
                        "binary_sensor.wei_neng_wai_zhi_beng", "binary_sensor.floor_heat_control_fault",
                        "climate.vaillant_plus_g9c9oxe7o9x7rp6h67ocnc_climate",
                        "switch.lumi_cn_lumi_158d0001a5d316_v1_on_p_2_1")):
                        return False
                    return (entry.state is ConfigEntryState.LOADED and
                            hass.states.is_state("input_boolean.floor_heat_automation_enabled", "on"))
                async with asyncio.timeout(100):
                    result = await refresh(hass.config_entries.options, entry, commit, ready)
                return {"ok": True, **result}
            except Exception as exc:
                _LOGGER.warning("Xiaomi Home maintenance failed (%s)", type(exc).__name__)
                return {"ok": False, "reason": type(exc).__name__, "line": exc.__traceback__.tb_lineno, "stage": str(exc) if type(exc) is ValueError and str(exc).startswith(("unexpected Xiaomi", "review list", "device filters", "conditions changed", "another config", "home selection", "Xiaomi Home is", "option mismatch")) else "validation"}

    async_register_admin_service(hass, DOMAIN, "update_devices", update,
        schema=vol.Schema({vol.Optional("preview", default=True): cv.boolean, vol.Optional("require_idle", default=False): cv.boolean}),
        supports_response=SupportsResponse.ONLY)
    return True
