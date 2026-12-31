"""Recover verified lag observations in the model owner's normal startup transaction."""

from __future__ import annotations

import logging

from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .response_lag import RoomResponseLag, _MAX_SAMPLES


_LOGGER = logging.getLogger(__name__)


def _validated(history, now):
    validator = RoomResponseLag(0)
    if not validator.restore_state(history, now):
        raise ValueError("invalid or overlapping response lag samples")
    return validator.export_state()["samples"]


def merge_lag_backfill(existing, pending, model_id, now):
    """Return a bounded history, preferring persisted samples for the same opening."""
    if (not isinstance(pending, dict) or set(pending) != {"model", "samples"}
            or pending["model"] != model_id or not pending["samples"]):
        raise ValueError("backfill model or payload does not match this sensor")
    samples = _validated(existing, now)
    additions = _validated({"version": 1, "samples": pending["samples"]}, now)
    for sample in additions:
        # Archive times are rounded to milliseconds; live times carry more precision.
        match = next((s for s in samples if abs(s["opened_at"] - sample["opened_at"]) <= 1), None)
        if match is None:
            samples.append(sample)
            continue
        # Confirmation callback times may differ between HA and archive sampling.
        # The two times bracketing the trough and their estimate must still agree.
        if any(abs(match[key] - sample[key]) > 0.005
               for key in ("lower_minutes", "upper_minutes", "lag_minutes")):
            raise ValueError("conflicting estimates for an already recorded valve opening")
    samples.sort(key=lambda s: s["opened_at"])
    if any(a["confirmed_at"] >= b["opened_at"] for a, b in zip(samples, samples[1:])):
        raise ValueError("backfill overlaps a recorded heating cycle")
    return {"version": 1, "samples": samples[-_MAX_SAMPLES:]}


async def async_apply_lag_backfill(hass, model_id, store, stored, lag, now):
    """Consume a private per-model inbox before this sensor starts observing events."""
    inbox = Store(hass, 1, f"{DOMAIN}.lag_backfill.{model_id}", private=True)
    try:
        pending = await inbox.async_load()
        if pending is None:
            return
        current = stored.get("response_lag")
        merged = merge_lag_backfill(current, pending, model_id, now)
        if merged != current:
            updated = {**stored, "response_lag": merged}
            await store.async_save(updated)
            # The owner may have a shutdown write pending in memory. A separate
            # reader also catches I/O failures that Store logs without raising.
            reader = Store(hass, 1, store.key, read_only=True)
            if await reader.async_load() != updated:
                raise OSError("the recovered model Store did not pass readback")
            if not lag.restore_state(merged, now):
                raise ValueError("the recovered model rejected its lag samples")
        # Failure or a power loss here leaves a repeatable, deduplicated import.
        await inbox.async_remove()
        _LOGGER.info("%s: recovered response lag history (%d samples)",
                     model_id, len(merged["samples"]))
    except Exception:
        # The room continues on its last verified data; the inbox is retried at startup.
        _LOGGER.exception("%s: could not finish response lag backfill", model_id)
