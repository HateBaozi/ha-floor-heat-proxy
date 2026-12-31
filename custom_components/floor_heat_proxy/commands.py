"""Bound device service calls without waiting indefinitely for cancellation."""
import asyncio
import logging

_LOGGER = logging.getLogger(__name__)


class BoundedCommands:
    def __init__(self, hass, timeout=5):
        self.hass = hass
        self.timeout = timeout
        self.pending = {}

    async def execute(self, entity_id, command, context=None):
        domain = entity_id.split(".")[0]
        if (domain, command) not in {("switch", "on"), ("switch", "off"),
                                     ("climate", "heat"), ("climate", "off")}:
            raise ValueError("Unsupported heating command")
        previous = self.pending.get(entity_id)
        if previous is not None and not previous.done():
            _LOGGER.error("Heating command still pending for %s; not duplicating", entity_id)
            return False
        service = "set_hvac_mode" if domain == "climate" else "turn_" + command
        data = {"entity_id": entity_id}
        if domain == "climate":
            data["hvac_mode"] = command
        task = asyncio.create_task(self.hass.services.async_call(
            domain, service, data, blocking=True, context=context))
        self.pending[entity_id] = task

        def completed(done):
            if self.pending.get(entity_id) is done:
                self.pending.pop(entity_id, None)
            if not done.cancelled():
                error = done.exception()
                if error is not None:
                    _LOGGER.error("Heating command failed for %s: %s", entity_id, error)
        task.add_done_callback(completed)
        try:
            done, _ = await asyncio.wait({task}, timeout=self.timeout)
            if not done:
                task.cancel()
                _LOGGER.error("Heating command timed out for %s (%s)", entity_id, command)
                return False
            return not task.cancelled() and task.exception() is None
        except asyncio.CancelledError:
            task.cancel()
            raise


class DeviceFailures:
    """Count unconfirmed attempts by physical device, with one notification."""

    def __init__(self, resolve, notify, dismiss):
        self.resolve = resolve
        self.notify = notify
        self.dismiss = dismiss
        self.failures = {}
        self.alerted = set()

    def report(self, entity_id, success):
        device_id, name = self.resolve(entity_id)
        failed = self.failures.setdefault(device_id, {})
        notification_id = "floor_heat_device_" + device_id.replace(".", "_")
        if success:
            failed.pop(entity_id, None)
            if not failed:
                self.failures.pop(device_id, None)
                self.alerted.discard(device_id)
                self.dismiss(notification_id)
            return
        failed[entity_id] = failed.get(entity_id, 0) + 1
        count = sum(failed.values())
        _LOGGER.warning("Heating device %s: unconfirmed attempt %s (%s)", name, count, entity_id)
        if count > 3 and device_id not in self.alerted:
            self.alerted.add(device_id)
            self.notify(notification_id, "地暖设备连续执行失败", (
                f"{name} 已累计 {count} 次未确认执行成功（同一设备的开关合并计数）。"
                f"相关实体：{', '.join(failed)}。请检查设备和家庭网络。"
                "自动控制会按当前需求继续周期检查重试，不会重载集成。"
                "供热需求归零时先停锅炉、按泵信号停泵，关阀失败不阻挡停热。"
            ))
