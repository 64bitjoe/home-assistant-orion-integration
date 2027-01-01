"""Invented official-API payloads, built from the documented field list.

No value here comes from a real account.
"""

from __future__ import annotations

import copy

DEVICE_ID = "11111111-1111-4111-8111-111111111111"
OTHER_DEVICE_ID = "99999999-9999-4999-8999-999999999999"
SERIAL = "TESTSERIAL001"
OWNER_ID = "22222222-2222-4222-8222-222222222222"
# The same person in the app API, which may number people differently.
APP_OWNER_ID = "44444444-4444-4444-8444-444444444444"
PARTNER_ID = "33333333-3333-4333-8333-333333333333"

RELATIVE = [{"in": i, "out": 27.5 + 1.5 * i} for i in range(-10, 11)]


def _user(uid: str, first: str) -> dict:
    return {
        "id": uid,
        "first_name": first,
        "last_name": "Invented",
        "name": f"{first} Invented",
        "profile_image_url": None,
        "user_type": None,
        "can_update_anonymous_user": False,
    }


def devices(user_id: str = OWNER_ID, device_id: str = DEVICE_ID) -> dict:
    other, name = (
        (PARTNER_ID, "Partnerella") if user_id == OWNER_ID else (OWNER_ID, "Ownerby")
    )
    return {
        "user_id": user_id,
        "features": {"cycle_tracking": False},
        "devices": [
            {
                "id": device_id,
                "serial_number": SERIAL,
                "name": "Invented Bed",
                "model": "OSCT001-1",
                "type": "control_tower",
                "orientation": "left",
                "timezone": "America/New_York",
                "default_zone_id": "zone_a",
                "capabilities": {"alarms": {"sound": False}},
                "members": {"count": 2, "limit": 4},
                "permissions": {"role": "owner", "expiry": None},
                "temperature_range": {"min": 10, "max": 45},
                "temperature_scale": {"relative": copy.deepcopy(RELATIVE)},
                "shared_with": [{"is_away": False, "user": _user(other, name)}],
                "zones": [
                    {
                        "id": "zone_a",
                        "controls_enabled": True,
                        "user": _user(OWNER_ID, "Ownerby"),
                    },
                    {
                        "id": "zone_b",
                        "controls_enabled": True,
                        "user": _user(PARTNER_ID, "Partnerella"),
                    },
                ],
            }
        ],
        "shared_with": [{"is_away": False, "user": _user(other, name)}],
    }


def _sensor(**over) -> dict:
    return {
        "breath_rate": None,
        "heart_rate": None,
        "hrv": 0,
        "firmware_version": "1.0",
        "hardware_version": "2.0",
        "is_working": True,
        "sign_of_asleep": 1,
        "sign_of_wake_up": 1,
        "status": 0,
        "status_text": "left_bed",
        "timestamp": 1,
        "uptime": 1,
        **over,
    }


def live() -> dict:
    return {
        "serial_number": SERIAL,
        "model": "OSCT001-1",
        "is_in_water_fill_mode": False,
        "led_brightness": 40,
        "quiet_mode": False,
        "water_fill": "unknown",
        "zones": [
            {"id": "zone_a", "on": True, "temp": 21.5},
            {"id": "zone_b", "on": False, "temp": 27.5},
        ],
        "status": {
            "online": True,
            "system_state": "running",
            "firmware": {"cb": "9.9.1", "ib": "9.9.2"},
            "firmware_update": {"in_progress": False, "workflow_id": "wf-invented"},
            "pending_update": {"is_available": False},
            "network": {
                "ip": "192.0.2.7",
                "mac": "02:00:00:00:00:07",
                "name": "InventedWifi",
                "rssi": -51,
                "uptime": 10,
                "last_seen": 20,
            },
            "safety": {"error": False, "error_codes": [], "error_descriptions": []},
            "sensors": {
                "sensor1": _sensor(
                    status_text="normal", heart_rate=58, breath_rate=14.0
                ),
                "sensor2": _sensor(),
            },
            "zones": [
                {"id": "zone_a", "temp": 23.0, "thermal_state": "heating"},
                {"id": "zone_b", "temp": 26.0, "thermal_state": "standby"},
            ],
        },
    }


def sleep_configuration(is_away: bool = False) -> dict:
    return {
        "configuration": {
            "away": {
                "is_away": is_away,
                "return_device_id": None,
                "returns_at": None,
            },
            "temperature": {"control_unit": 1, "display_unit": "relative"},
            "zone_split_mode": "split",
        }
    }


def _phases(bed="22:30", night="23:30", dawn="05:30", alarm="06:45", temps=None):
    temps = temps or (26.0, 24.5, 23, 29.0)
    return [
        {"phase": p, "time": t, "temp_c": c, "changes": [], "shape": []}
        for p, t, c in zip(
            ("bedtime", "night", "dawn", "alarm"), (bed, night, dawn, alarm), temps
        )
    ]


def schedules() -> dict:
    def plan(uid: str, **kw) -> dict:
        return {
            "user_id": uid,
            "timezone": "America/New_York",
            "today": "2026-12-03",
            "advanced_curve": False,
            "features": {"orion_intelligence": True},
            "highlight": None,
            "programs": [],
            "nights": [
                # A later night that has a change; listed first on purpose.
                {
                    "sleep_day": "2026-12-05",
                    "enabled": False,
                    "alarm_enabled": False,
                    "phases": _phases(bed="01:00"),
                },
                {
                    "sleep_day": "2026-12-03",
                    "enabled": True,
                    "alarm_enabled": False,
                    "phases": _phases(**kw),
                },
            ],
            "week": [
                {
                    "day": "thursday",
                    "enabled": True,
                    "alarm_enabled": True,
                    "phases": _phases(bed="21:00"),
                }
            ],
        }

    return {
        "schedules": {
            OWNER_ID: plan(OWNER_ID),
            PARTNER_ID: plan(PARTNER_ID, bed="20:00"),
        }
    }


def session(
    sid: str,
    zone: str,
    start: str,
    end: str | None,
    *,
    in_progress: bool = False,
    device_id: str = DEVICE_ID,
    user_id: str = OWNER_ID,
    target_date: str | None = None,
) -> dict:
    return {
        "session_id": sid,
        "zone_id": zone,
        "combined_zone_ids": None,
        "is_combined": False,
        "is_in_progress": in_progress,
        "start_time": start,
        "end_time": end,
        "in_bed_start_time": start,
        "in_bed_end_time": end,
        "target_date": target_date,
        "confidence": 0.9,
        "device": {"id": device_id, "serial_number": SERIAL, "name": "Invented Bed"},
        "user": {**_user(user_id, "Ownerby"), "email": "invented@example.com"},
    }


def _metrics(rows: dict[str, dict]) -> dict:
    """rows: {session_id: {"asleep": minutes, "hr": bpm}}."""

    def vit(sid, v):
        return {
            "session_id": sid,
            "average": v,
            "min": v - 5,
            "max": v + 5,
            "values": [v, None, v],
        }

    return {
        "sleep_duration": {
            "unit": "minutes",
            "sessions": [
                {
                    "session_id": sid,
                    "time_asleep": r["asleep"],
                    "deep_sleep": 80.5,
                    "rem_sleep": 90,
                    "light_sleep": 200.5,
                    "awake_time": 12,
                    "hypnogram": [1, None, 2],
                }
                for sid, r in rows.items()
            ],
        },
        "heart_rate": {"sessions": [vit(s, r["hr"]) for s, r in rows.items()]},
        "breath_rate": {"sessions": [vit(s, 14.5) for s in rows]},
        "hrv": {"sessions": [vit(s, 45) for s in rows]},
        "body_movements": {
            "unit": "seconds",
            "sessions": [
                {
                    "session_id": s,
                    "movement_rate": 3.4,
                    "total_seconds": 216,
                    "left_bed_seconds": None,
                    "values": [0, 1],
                }
                for s in rows
            ],
        },
    }


def insights(zone: str = "zone_a", user_id: str = OWNER_ID, hr: int = 55) -> dict:
    day2 = "2026-12-02"
    day3 = "2026-12-03"
    return {
        "user_id": user_id,
        "timezone": "America/Los_Angeles",
        "bundle": False,
        "has_subscription": True,
        "granularities": {
            "day": {
                "range": {"count": 2, "start_date": day2, "end_date": day3},
                "overview": {
                    day2: {"score": 71, "rating": "Good"},
                    day3: {"score": 84, "rating": "Good"},
                },
                "data": {
                    day2: {
                        "overview": {"score": 71},
                        "sessions": [
                            session(
                                "s-old",
                                zone,
                                "2026-12-02T03:30:00Z",
                                "2026-12-02T11:30:00Z",
                                user_id=user_id,
                            )
                        ],
                        "metrics": _metrics({"s-old": {"asleep": 300, "hr": 70}}),
                    },
                    day3: {
                        "overview": {"score": 84},
                        "sessions": [
                            session(
                                "s-new",
                                zone,
                                "2026-12-03T03:30:00Z",
                                "2026-12-03T11:30:00Z",
                                user_id=user_id,
                            )
                        ],
                        "metrics": _metrics({"s-new": {"asleep": 371, "hr": hr}}),
                    },
                },
            },
            "week": {"range": {"count": 0, "start_date": None, "end_date": None}},
            "month": {"range": {"count": 0, "start_date": None, "end_date": None}},
        },
    }
