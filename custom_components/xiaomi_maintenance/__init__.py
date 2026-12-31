"""Protect all Xiaomi device-list writes with a version-bound preview."""
import asyncio
import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.loader import async_get_integration

from .flow import refresh
from .guard import Blocked, Gate, check_states, check_versions, disk_version, mapping

DOMAIN = "xiaomi_maintenance"
_LOGGER = logging.getLogger(__name__)
ROOM = vol.Schema({vol.Required("temp"): cv.entity_id, vol.Required("valve"): cv.entity_id},
                  extra=vol.ALLOW_EXTRA)
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({
    vol.Required("anchor"): cv.entity_id,
    vol.Required("rooms"): [ROOM],
    vol.Required("pump"): cv.entity_id,
})}, extra=vol.ALLOW_EXTRA)
BOILER = "climate.vaillant_plus_g9c9oxe7o9x7rp6h67ocnc_climate"
SIGNAL = "binary_sensor.wei_neng_wai_zhi_beng"


async def async_setup(hass, config):
    cfg = config[DOMAIN]
    targets = [r[k] for r in cfg["rooms"] for k in ("temp", "valve")] + [cfg["pump"]]
    lock = asyncio.Lock()
    gate = Gate()
    manifest = hass.config.path("custom_components", "xiaomi_home", "manifest.json")

    def state(key):
        obj = hass.states.get(key)
        return obj.state if obj else None

    async def identity():
        loaded = (await async_get_integration(hass, "xiaomi_home")).manifest.get("version")
        installed = await hass.async_add_executor_job(disk_version, manifest)
        update = hass.states.get("update.xiaomi_home_update")
        version = check_versions(loaded, installed, update.attributes.get("installed_version") if update else None)
        registry = er.async_get(hass)
        anchor = registry.async_get(cfg["anchor"])
        entry = anchor and hass.config_entries.async_get_entry(anchor.config_entry_id)
        if not entry or entry.domain != "xiaomi_home" or entry.state is not ConfigEntryState.LOADED:
            raise Blocked("小米集成或老人房温度计未就绪")
        entities = mapping(targets, entry.entry_id, registry.async_get)
        if state(BOILER) not in ("heat", "off") or state(SIGNAL) not in ("on", "off"):
            raise Blocked("锅炉或外置泵反馈未就绪")
        return entry, (version, entry.entry_id, entities)

    async def run(call):
        entry, key = await identity()
        approved = gate.matches(key)
        check = call.data.get("check_upgrade", False)
        commit = not call.data.get("preview", True)
        if check and commit:
            raise Blocked("升级检查仅允许预演")
        if commit and not approved:
            raise Blocked("当前版本尚未通过升级预演")
        if check and approved:
            return {"ok": True, "version": key[0], "entities": len(targets),
                    "cached": True, "count": gate.count, "committed": False}
        if not commit:
            check_states(targets, state)

        async def ready():
            _, current = await identity()
            if not gate.matches(current) or current != key:
                raise Blocked("确认前版本或实体发生变化")
            if call.data.get("require_idle") and not all(state(k) == "off" for k in (
                    "binary_sensor.floor_heat_any_demand", "binary_sensor.floor_heat_any_valve_on",
                    SIGNAL, "binary_sensor.floor_heat_control_fault", BOILER, cfg["pump"])):
                return False
            return state("input_boolean.floor_heat_automation_enabled") == "on"

        result = await refresh(hass.config_entries.options, entry, commit, ready)
        if not commit:
            _, after = await identity()
            check_states(targets, state)
            gate.approve(key, after, result)
        return {"ok": True, "version": key[0], "entities": len(targets), "cached": False, **result}

    async def update(call):
        if lock.locked():
            return {"ok": False, "reason": "busy"}
        async with lock:
            try:
                async with asyncio.timeout(100):
                    return await run(call)
            except Exception as exc:
                gate.clear()
                reason = str(exc) if isinstance(exc, Blocked) else f"小米配置流程检查失败 ({type(exc).__name__})"
                _LOGGER.warning("Xiaomi maintenance paused: %s", reason)
                return {"ok": False, "reason": reason, "blocked": True}

    async_register_admin_service(hass, DOMAIN, "update_devices", update,
        schema=vol.Schema({vol.Optional("preview", default=True): cv.boolean,
                           vol.Optional("check_upgrade", default=False): cv.boolean,
                           vol.Optional("require_idle", default=False): cv.boolean}),
        supports_response=SupportsResponse.ONLY)
    return True
