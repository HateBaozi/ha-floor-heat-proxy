"""Run the Xiaomi Home options dialog, using its own defaults and validation."""


def expect(form, step):
    if (form.get("type") != "form" or form.get("step_id") != step
            or any((form.get("errors") or {}).values())):
        raise ValueError(f"unexpected Xiaomi Home dialog at {step}")


async def refresh(manager, entry, commit, ready):
    if manager.async_progress_by_handler(entry.entry_id):
        raise ValueError("another configuration session is active")
    original = entry.data
    form = await manager.async_init(entry.entry_id)
    flow_id = form.get("flow_id")
    try:
        async def submit(step, changes):
            nonlocal form
            expect(form, step)
            # Calling the Voluptuous schema supplies current user preferences.
            body = form["data_schema"](changes)
            if any(body.get(key) != val for key, val in changes.items()):
                raise ValueError("option mismatch")
            form = await manager.async_configure(flow_id, user_input=body)

        await submit("config_options", {"update_devices": True})
        expect(form, "homes_select")
        homes = list(original["home_selected"])
        if not homes or set(form["data_schema"]({})["home_infos"]) != set(homes):
            raise ValueError("home selection changed")
        count = int(form["description_placeholders"]["local_count"])
        filters = original.get("devices_filter") or {}
        await submit("homes_select", {"home_infos": homes, "devices_filter": bool(filters)})
        if filters:
            expect(form, "devices_filter")
            defaults = form["data_schema"]({})
            for name in ("room_list", "type_list", "model_list", "device_list"):
                if set(defaults[name]) != set(filters.get(name, {}).get("items", [])):
                    raise ValueError("device filters changed")
            await submit("devices_filter", {})
        expect(form, "config_confirm")
        totals = form["description_placeholders"]
        added, removed = int(totals["devices_add"]), int(totals["devices_remove"])
        if count < 1 or removed or added < 0 or added > max(5, count // 10):
            raise ValueError(f"review list changes +{added} -{removed}")
        if commit:
            if entry.data != original or not await ready():
                raise ValueError("conditions changed during refresh")
            await submit("config_confirm", {"confirm": True})
            if form.get("type") != "create_entry":
                raise ValueError("configuration not confirmed")
        return {"count": count, "added": added, "removed": removed, "committed": commit}
    finally:
        if flow_id and form.get("type") == "form":
            try:
                manager.async_abort(flow_id)
            except Exception:
                # A timed-out flow can already have been removed by HA.
                if any(f["flow_id"] == flow_id for f in manager.async_progress()):
                    raise
