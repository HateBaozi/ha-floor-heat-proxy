"""A successful dry run is valid for one loaded version and registry mapping."""
import json
import math
from pathlib import Path


class Blocked(ValueError):
    """Reasons are safe to display in a notification."""


def disk_version(filename):
    manifest = json.loads(Path(filename).read_text(encoding="utf8"))
    if manifest.get("domain") != "xiaomi_home":
        raise Blocked("小米插件清单异常")
    return manifest.get("version")


def check_versions(loaded, installed, hacs=None):
    if not isinstance(loaded, str) or not loaded or loaded != installed:
        raise Blocked("运行版本和磁盘版本不一致，请在升级完成后重启 HA")
    if hacs and str(hacs).lstrip("v") != loaded.lstrip("v"):
        raise Blocked("HACS 版本和运行版本不一致")
    return loaded


def mapping(targets, entry_id, lookup):
    if len(targets) != 17 or len(set(targets)) != 17:
        raise Blocked("地暖监控清单不完整")
    result = []
    for key in targets:
        entity = lookup(key)
        if (not entity or entity.disabled_by is not None or entity.platform != "xiaomi_home"
                or entity.config_entry_id != entry_id):
            raise Blocked(f"小米实体缺失、禁用或归属变化 {key}")
        result.append((key, entity.unique_id))
    return tuple(result)


def check_states(targets, lookup):
    for key in targets:
        value = lookup(key)
        if key.startswith("sensor."):
            try:
                if math.isfinite(float(value)):
                    continue
            except (TypeError, ValueError):
                pass
        elif value in ("on", "off"):
            continue
        raise Blocked(f"地暖实体未就绪 {key}")


class Gate:
    def __init__(self):
        self.proof = None
        self.count = 0

    def clear(self):
        self.proof = None

    def matches(self, identity):
        if identity is not None and identity == self.proof:
            return True
        self.clear()
        return False

    def approve(self, before, after, result):
        self.clear()
        if before is None or before != after or result.get("committed") is not False:
            raise Blocked("预演期间版本或实体发生变化")
        if result.get("removed") != 0 or result.get("count", 0) < 1:
            raise Blocked("设备列表预演异常")
        self.count = result["count"]
        self.proof = after
