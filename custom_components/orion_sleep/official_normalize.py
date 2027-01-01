"""Turn official Orion API answers into the shapes the entities already read.

Imports nothing outside the standard library, so it can be unit-tested
standalone. Only the fields that entities use are copied: names, e-mail
addresses, people lists and per-epoch readings are dropped here, so they never
reach the coordinator or a diagnostics download.

Units, as documented at docs.orionsleep.com: temperatures in Celsius,
``sleep_duration`` in minutes, ``body_movements`` in seconds, schedule times as
24-hour ``HH:MM`` in the bed's own time zone.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"(\d{2}:\d{2})(:\d{2})?")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_DEVICE_FIELDS = (
    "id",
    "serial_number",
    "name",
    "model",
    "type",
    "orientation",
    "timezone",
    "default_zone_id",
    "temperature_range",
)
_LIVE_FIELDS = (
    "serial_number",
    "model",
    "led_brightness",
    "quiet_mode",
    "water_fill",
    "is_in_water_fill_mode",
)
_SLEEP_FIELDS = (
    "time_asleep",
    "deep_sleep",
    "rem_sleep",
    "light_sleep",
    "awake_time",
)
_VITAL_FIELDS = ("average", "min", "max")
_MOVEMENT_FIELDS = ("movement_rate", "total_seconds", "left_bed_seconds")


class UnexpectedShape(ValueError):
    """The answer does not look like what the API documents."""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> list[dict]:
    """The dict items of a list; anything else is skipped."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _numbers(row: dict | None, fields: tuple[str, ...]) -> dict:
    return {} if row is None else {f: _number(row.get(f)) for f in fields}


def _is_date(value: Any) -> bool:
    return isinstance(value, str) and _DATE.fullmatch(value) is not None


# ── Devices ───────────────────────────────────────────────────────────


def normalize_devices(payload: Any) -> list[dict]:
    """``GET /v1/devices`` -> the coordinator's device list."""
    if not isinstance(payload, dict) or not isinstance(payload.get("devices"), list):
        raise UnexpectedShape("devices")
    result = []
    for raw in _dicts(payload["devices"]):
        device = {k: raw[k] for k in _DEVICE_FIELDS if raw.get(k) is not None}
        relative = _dict(raw.get("temperature_scale")).get("relative")
        device["temperature_scale"] = {"relative": _dicts(relative)}
        device["zones"] = []
        for zone in _dicts(raw.get("zones")):
            user_id = _dict(zone.get("user")).get("id")
            device["zones"].append(
                {"id": zone.get("id"), "user": {"id": user_id} if user_id else None}
            )
        result.append(device)
    return result


def account_id(payload: Any) -> str | None:
    """The user id the key belongs to."""
    value = _dict(payload).get("user_id")
    return value if isinstance(value, str) and value else None


def other_account_ids(payload: Any) -> set[str]:
    """Ids of the other people named in a device list."""
    root = _dict(payload)
    people = _dicts(root.get("shared_with"))
    for device in _dicts(root.get("devices")):
        people += _dicts(device.get("shared_with")) + _dicts(device.get("zones"))
    ids = {_dict(p.get("user")).get("id") for p in people}
    return {i for i in ids if isinstance(i, str)} - {account_id(payload)}


# ── Live state ────────────────────────────────────────────────────────


def normalize_live(payload: Any) -> dict:
    """``GET /v1/devices/{id}`` -> the app API's live-snapshot shape."""
    if not isinstance(payload, dict) or not isinstance(payload.get("zones"), list):
        raise UnexpectedShape("live state")
    status = _dict(payload.get("status"))
    live = {k: payload[k] for k in _LIVE_FIELDS if k in payload}
    live["zones"] = _dicts(payload["zones"])
    live["status"] = {
        "online": status.get("online"),
        "firmware": _dict(status.get("firmware")),
        "network": _dict(status.get("network")),
        "safety": _dict(status.get("safety")),
        "sensors": {
            name: block
            for name, block in _dict(status.get("sensors")).items()
            if isinstance(block, dict)
        },
        "zones": _dicts(status.get("zones")),
    }
    return live


# ── Away ──────────────────────────────────────────────────────────────


def normalize_away(payload: Any) -> bool | None:
    """``GET /v1/sleep-configuration`` -> is the key's owner away (None: not set)."""
    if not isinstance(payload, dict) or "configuration" not in payload:
        raise UnexpectedShape("sleep configuration")
    value = _dict(_dict(payload["configuration"]).get("away")).get("is_away")
    return value if isinstance(value, bool) else None


# ── Schedules ─────────────────────────────────────────────────────────


def _hhmm(value: Any) -> str | None:
    match = _TIME.fullmatch(value) if isinstance(value, str) else None
    return match[1] if match else None


def _schedule_entry(night: dict) -> dict:
    """One official night or weekday in the old field names.

    There is deliberately no ``day`` number: the app API's numbering is not
    known for certain, and a wrong one would change another day's schedule.
    """
    phases = {p.get("phase"): p for p in _dicts(night.get("phases"))}
    bedtime, asleep, dawn, alarm = (
        _dict(phases.get(name)) for name in ("bedtime", "night", "dawn", "alarm")
    )
    return {
        "bedtime": _hhmm(bedtime.get("time")),
        "bedtime_temp": _number(bedtime.get("temp_c")),
        "phase_1_temp": _number(asleep.get("temp_c")),
        "phase_2_temp": _number(dawn.get("temp_c")),
        "wakeup": _hhmm(alarm.get("time")),
        "wakeup_temp": _number(alarm.get("temp_c")),
        "bedtime_is_active": night.get("enabled") is True,
        "wakeup_is_active": night.get("alarm_enabled") is True,
    }


def _tonight(plan: dict) -> dict | None:
    """Tonight: the first listed night, else the weekly entry for ``today``."""
    nights = [n for n in _dicts(plan.get("nights")) if _is_date(n.get("sleep_day"))]
    if nights:
        night = min(nights, key=lambda n: n["sleep_day"])
        return {"sleep_day": night["sleep_day"], **_schedule_entry(night)}
    today = plan.get("today")
    if not _is_date(today):
        return None
    try:
        weekday = _WEEKDAYS[date.fromisoformat(today).weekday()]
    except ValueError:
        return None
    for day in _dicts(plan.get("week")):
        if str(day.get("day")).lower()[:3] == weekday:
            return {"sleep_day": today, **_schedule_entry(day)}
    return None


def normalize_schedules(payload: Any) -> dict:
    """``GET /v1/schedules`` -> ``{schedules, today_sleep_schedule}`` by user id."""
    plans = _dict(payload).get("schedules")
    if not isinstance(plans, dict):
        raise UnexpectedShape("schedules")
    today: dict[str, dict] = {}
    week: dict[str, list[dict]] = {}
    for user_id, plan in plans.items():
        if not isinstance(plan, dict):
            continue
        if (tonight := _tonight(plan)) is not None:
            today[user_id] = tonight
        week[user_id] = [
            {"weekday": d.get("day"), **_schedule_entry(d)}
            for d in _dicts(plan.get("week"))
        ]
    return {"schedules": week, "today_sleep_schedule": today}


# ── Insights ──────────────────────────────────────────────────────────


def insights_anchor(bed_today: date, pacific_today: date) -> str | None:
    """The ``anchor`` to ask for, or None to use the API's own default.

    The API takes "today" from Pacific time for every caller. A bed further
    east reaches a new date hours earlier, and without an anchor last night
    would stay missing until Pacific midnight.
    """
    return bed_today.isoformat() if bed_today > pacific_today else None


def _start(session: dict) -> datetime:
    for field in ("start_time", "in_bed_start_time"):
        try:
            value = datetime.fromisoformat(session.get(field) or "")
        except (TypeError, ValueError):
            continue
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def _zone_id(session: dict) -> str | None:
    if session.get("zone_id"):
        return session["zone_id"]
    combined = session.get("combined_zone_ids")
    return combined[0] if isinstance(combined, list) and combined else None


def _session(raw: dict, metrics: dict) -> dict:
    """One session with the metric rows that carry its ``session_id``."""
    session_id = raw.get("session_id")

    def row(metric: str) -> dict | None:
        for item in _dicts(_dict(metrics.get(metric)).get("sessions")):
            if session_id and item.get("session_id") == session_id:
                return item
        return None

    return {
        "session_id": session_id,
        "zone_id": _zone_id(raw),
        "is_in_progress": raw.get("is_in_progress") is True,
        "start_time": raw.get("start_time"),
        "end_time": raw.get("end_time"),
        "confidence": _number(raw.get("confidence")),
        "sleep_summary": _numbers(row("sleep_duration"), _SLEEP_FIELDS),
        "heart_rate": _numbers(row("heart_rate"), _VITAL_FIELDS),
        "breath_rate": _numbers(row("breath_rate"), _VITAL_FIELDS),
        "hrv": _numbers(row("hrv"), _VITAL_FIELDS),
        "movement": _numbers(row("body_movements"), _MOVEMENT_FIELDS),
    }


def normalize_insights(payload: Any, device_ids: set[str] | None = None) -> dict:
    """``GET /v1/insights`` (days) -> the app API's ``{data, overview}`` shape.

    Sessions recorded on a bed outside ``device_ids`` are left out; zone names
    repeat on every bed, so they would land on the wrong side of this one.
    """
    day = _dict(_dict(payload).get("granularities")).get("day")
    if not isinstance(day, dict):
        raise UnexpectedShape("insights")

    data: dict[str, dict] = {}
    found: list[tuple[datetime, str, dict]] = []
    for key, period in _dict(day.get("data")).items():
        if not _is_date(key) or not isinstance(period, dict):
            continue
        score = _number(_dict(period.get("overview")).get("score"))
        data[key] = {"date": key, "score": score, "sessions": []}
        metrics = _dict(period.get("metrics"))
        for raw in _dicts(period.get("sessions")):
            bed = _dict(raw.get("device")).get("id")
            if device_ids and bed and bed not in device_ids:
                continue
            # A night in progress sits under "today" until it ends. File it
            # where it will end up, so that it counts as the newest.
            target = raw.get("target_date")
            target = target[:10] if isinstance(target, str) else None
            filed = max(key, target) if _is_date(target) else key
            found.append((_start(raw), filed, _session(raw, metrics)))

    # Readers take the last match of a day, so keep each day in time order.
    for _, key, session in sorted(found, key=lambda item: item[0]):
        data.setdefault(key, {"date": key, "score": None, "sessions": []})
        data[key]["sessions"].append(session)

    overview = {
        key: {"score": _number(_dict(value).get("score"))}
        for key, value in _dict(day.get("overview")).items()
        if _is_date(key)
    }
    return {"data": data, "overview": overview}
