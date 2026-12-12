"""Project monitor state onto the read-only dashboard's explicit display fields."""
from .telemetry_history import TelemetryHistory


def _fields(record, names):
    return {name: record[name] for name in names if name in record}


def readings(series):
    return _fields(series, TelemetryHistory.CHANNELS)


def _telemetry(data):
    values = _fields(data, ("updated_at", "historical", "history_end", "bed", "nozzle", "bed_target",
                            "nozzle_target", "chamber", "fan_percent", "speed_percent", "wifi_dbm"))
    if "history" in data:
        values["history"] = readings(data["history"])
    if "feeder" in data:
        feeder = data["feeder"]
        slot_keys = ("present", "material", "rgb", "colour")
        values["feeder"] = {
            **_fields(feeder, ("active", "connected")),
            "external": _fields(feeder.get("external", {}), slot_keys),
            "slots": [_fields(slot, slot_keys) for slot in feeder.get("slots", [])],
        }
    return values


def dashboard_status(state, *, owner):
    prefs = state["preferences"]
    if owner:
        return {**state, "can_configure": True, "minutes": prefs["minutes"]}
    view = _fields(state, ("printer_model", "camera_protocol", "phase", "next_check", "history_id", "recheck_pending"))
    view["minutes"] = prefs["minutes"]
    view["ai_enabled"] = prefs.get("ai_enabled", True)
    view["builtin_camera_enabled"] = prefs.get("builtin_camera_enabled")
    view["preview"] = _fields(state.get("preview") or {}, ("state", "url", "time"))
    view["print_history"] = [_fields(event, ("time", "kind", "layer", "total"))
                             for event in state.get("print_history") or []]
    job = state.get("print_progress")
    view["print_progress"] = None
    if job:
        progress = _fields(job, ("state", "layer", "total", "eta", "remaining_minutes", "percent"))
        if job.get("telemetry") is not None:
            progress["telemetry"] = _telemetry(job["telemetry"])
        view["print_progress"] = progress
    # The formatted progress includes the private job name. Free-form error and
    # action text may also contain file paths; guests get the outcome fields only.
    view["last"] = _fields(state.get("last") or {}, (
        "time", "event", "printer_state", "verdict", "recheck", "resume_confirmed",
    ))
    return view
