"""Tests for the dependency-free official-API normaliser."""

import importlib.util
import json
import pathlib
import sys
from datetime import date

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import official_fixtures as fx  # noqa: E402

_DIR = pathlib.Path(__file__).parent.parent / "custom_components" / "orion_sleep"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"orion_{name}", _DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


norm = _load("official_normalize")
util = _load("util")
live_state = _load("live_state")


# ── Devices ───────────────────────────────────────────────────────────


def test_devices_keep_what_entities_read():
    (device,) = norm.normalize_devices(fx.devices())
    assert device["id"] == fx.DEVICE_ID
    assert device["serial_number"] == fx.SERIAL
    assert device["name"] == "Invented Bed"
    assert device["model"] == "OSCT001-1"
    assert device["temperature_range"] == {"min": 10, "max": 45}
    assert device["temperature_scale"]["relative"] == fx.RELATIVE
    assert [z["id"] for z in device["zones"]] == ["zone_a", "zone_b"]
    assert all(z["user"] for z in device["zones"])


def test_devices_drop_personal_details():
    text = json.dumps(norm.normalize_devices(fx.devices()))
    assert "Ownerby" not in text
    assert "Partnerella" not in text
    assert "shared_with" not in text


def test_empty_zone_has_no_user():
    payload = fx.devices()
    payload["devices"][0]["zones"][1]["user"] = None
    (device,) = norm.normalize_devices(payload)
    assert device["zones"][1]["user"] is None


@pytest.mark.parametrize("bad", [None, [], {}, {"devices": None}, "x"])
def test_bad_device_payload_is_rejected(bad):
    with pytest.raises(norm.UnexpectedShape):
        norm.normalize_devices(bad)


def test_account_ids():
    assert norm.account_id(fx.devices()) == fx.OWNER_ID
    assert norm.account_id({}) is None
    assert norm.other_account_ids(fx.devices()) == {fx.PARTNER_ID}


# ── Live state ────────────────────────────────────────────────────────


def test_live_feeds_the_existing_accessors():
    live = norm.normalize_live(fx.live())
    assert live_state.zone_setpoint(live, "zone_a") == 21.5
    assert live_state.zone_measured_temp(live, "zone_a") == 23.0
    assert live_state.zone_is_on(live, "zone_b") is False
    assert live_state.zone_thermal_state(live, "zone_a") == "heating"
    assert live_state.led_brightness(live) == 40
    assert live_state.wifi_rssi(live) == -51
    assert live_state.firmware(live) == {"cb": "9.9.1", "ib": "9.9.2"}
    assert live_state.safety_error(live) is False
    assert live["status"]["sensors"]["sensor2"]["heart_rate"] is None


def test_live_survives_null_blocks():
    payload = fx.live()
    payload["status"]["sensors"] = None
    payload["status"]["network"] = None
    payload["zones"].append(None)
    live = norm.normalize_live(payload)
    assert live["status"]["sensors"] == {}
    assert live_state.wifi_rssi(live) is None
    assert len(live["zones"]) == 2


@pytest.mark.parametrize("bad", [None, [], {}, {"zones": {}}])
def test_bad_live_payload_is_rejected(bad):
    with pytest.raises(norm.UnexpectedShape):
        norm.normalize_live(bad)


# ── Away ──────────────────────────────────────────────────────────────


def test_away():
    assert norm.normalize_away(fx.sleep_configuration(True)) is True
    assert norm.normalize_away(fx.sleep_configuration(False)) is False
    assert norm.normalize_away({"configuration": None}) is None
    with pytest.raises(norm.UnexpectedShape):
        norm.normalize_away({})


# ── Schedules ─────────────────────────────────────────────────────────


def test_tonight_becomes_the_old_schedule_shape():
    result = norm.normalize_schedules(fx.schedules())
    assert result["today_sleep_schedule"][fx.OWNER_ID] == {
        "sleep_day": "2026-12-03",
        "bedtime": "22:30",
        "bedtime_temp": 26.0,
        "phase_1_temp": 24.5,
        "phase_2_temp": 23,
        "wakeup": "06:45",
        "wakeup_temp": 29.0,
        "bedtime_is_active": True,
        "wakeup_is_active": False,
    }
    assert result["today_sleep_schedule"][fx.PARTNER_ID]["bedtime"] == "20:00"
    assert result["schedules"][fx.OWNER_ID][0]["bedtime"] == "21:00"


def test_schedule_never_invents_a_day_number():
    """``day`` is what the app API writes to; only the app API may supply it."""
    result = norm.normalize_schedules(fx.schedules())
    assert "day" not in result["today_sleep_schedule"][fx.OWNER_ID]
    assert "day" not in result["schedules"][fx.OWNER_ID][0]


def test_missing_phases_are_none():
    payload = fx.schedules()
    night = payload["schedules"][fx.OWNER_ID]["nights"][1]
    night["phases"] = [p for p in night["phases"] if p["phase"] in ("bedtime", "alarm")]
    tonight = norm.normalize_schedules(payload)["today_sleep_schedule"][fx.OWNER_ID]
    assert tonight["phase_1_temp"] is None
    assert tonight["phase_2_temp"] is None
    assert tonight["bedtime"] == "22:30"


def test_times_with_seconds_are_trimmed_and_odd_times_dropped():
    payload = fx.schedules()
    phases = payload["schedules"][fx.OWNER_ID]["nights"][1]["phases"]
    phases[0]["time"] = "22:30:00"
    phases[3]["time"] = "2026-12-04T11:45:00Z"
    tonight = norm.normalize_schedules(payload)["today_sleep_schedule"][fx.OWNER_ID]
    assert tonight["bedtime"] == "22:30"
    assert tonight["wakeup"] is None


def test_week_is_used_when_no_night_is_listed():
    payload = fx.schedules()
    payload["schedules"][fx.OWNER_ID]["nights"] = []
    tonight = norm.normalize_schedules(payload)["today_sleep_schedule"][fx.OWNER_ID]
    assert tonight["bedtime"] == "21:00"  # 2026-12-03 is a Thursday


def test_person_without_any_plan_is_left_out():
    payload = {"schedules": {fx.OWNER_ID: {"nights": [], "week": []}, "x": None}}
    assert norm.normalize_schedules(payload)["today_sleep_schedule"] == {}


def test_bad_schedules_are_rejected():
    with pytest.raises(norm.UnexpectedShape):
        norm.normalize_schedules({"schedules": []})


# ── Insights ──────────────────────────────────────────────────────────


def test_sessions_are_joined_with_their_metrics():
    data = norm.normalize_insights(fx.insights(), {fx.DEVICE_ID})["data"]
    session = util.latest_session_for_zone(data, "zone_a")
    assert session["session_id"] == "s-new"
    # Minutes, unchanged.
    assert session["sleep_summary"] == {
        "time_asleep": 371,
        "deep_sleep": 80.5,
        "rem_sleep": 90,
        "light_sleep": 200.5,
        "awake_time": 12,
    }
    assert session["heart_rate"] == {"average": 55, "min": 50, "max": 60}
    assert session["breath_rate"]["average"] == 14.5
    assert session["hrv"]["average"] == 45
    # Seconds, unchanged.
    assert session["movement"]["total_seconds"] == 216
    assert session["movement"]["movement_rate"] == 3.4
    assert util.latest_session_for_zone(data, "zone_b") is None


def test_scores():
    result = norm.normalize_insights(fx.insights())
    assert result["overview"]["2026-12-03"]["score"] == 84
    assert result["data"]["2026-12-02"]["score"] == 71


def test_unscored_day_is_none_not_an_error():
    payload = fx.insights()
    payload["granularities"]["day"]["overview"]["2026-12-04"] = None
    payload["granularities"]["day"]["overview"]["2026-12-03"]["score"] = None
    overview = norm.normalize_insights(payload)["overview"]
    assert overview["2026-12-04"]["score"] is None
    assert overview["2026-12-03"]["score"] is None


def test_session_from_another_bed_is_ignored():
    payload = fx.insights()
    payload["granularities"]["day"]["data"]["2026-12-03"]["sessions"].append(
        fx.session(
            "elsewhere",
            "zone_b",
            "2026-12-03T05:00:00Z",
            "2026-12-03T06:00:00Z",
            device_id=fx.OTHER_DEVICE_ID,
        )
    )
    data = norm.normalize_insights(payload, {fx.DEVICE_ID})["data"]
    assert util.latest_session_for_zone(data, "zone_b") is None


def test_latest_session_wins_whatever_the_order_or_offset():
    payload = fx.insights()
    day = payload["granularities"]["day"]["data"]["2026-12-03"]
    # 13:00-05:00 is 18:00Z: the newest, although its text sorts before 14:00Z.
    day["sessions"] = [
        fx.session("nap", "zone_a", "2026-12-03T13:00:00-05:00", None),
        fx.session("earlier", "zone_a", "2026-12-03T14:00:00Z", None),
        *day["sessions"],
    ]
    data = norm.normalize_insights(payload)["data"]
    assert util.latest_session_for_zone(data, "zone_a")["session_id"] == "nap"


def test_night_in_progress_is_newest_and_has_no_invented_values():
    payload = fx.insights()
    days = payload["granularities"]["day"]["data"]
    # Filed under an earlier key than the last completed night, because the
    # API's "today" is Pacific time.
    days["2026-12-02"]["sessions"].append(
        fx.session(
            "now",
            "zone_a",
            "2026-12-04T03:00:00Z",
            None,
            in_progress=True,
            target_date="2026-12-04",
        )
    )
    result = norm.normalize_insights(payload)
    session = util.latest_session_for_zone(result["data"], "zone_a")
    assert session["session_id"] == "now"
    assert session["is_in_progress"] is True
    assert session["sleep_summary"] == {}
    assert session["heart_rate"] == {}
    # Moving the session must not create a score for that day.
    assert "2026-12-04" not in result["overview"]
    assert result["data"]["2026-12-04"]["score"] is None


def test_combined_session_without_zone_uses_first_combined_zone():
    payload = fx.insights()
    session = payload["granularities"]["day"]["data"]["2026-12-03"]["sessions"][0]
    session["zone_id"] = None
    session["combined_zone_ids"] = ["zone_b", "zone_a"]
    data = norm.normalize_insights(payload)["data"]
    assert util.latest_session_for_zone(data, "zone_b")["session_id"] == "s-new"


def test_null_metrics_do_not_raise():
    payload = fx.insights()
    metrics = payload["granularities"]["day"]["data"]["2026-12-03"]["metrics"]
    metrics["hrv"] = None
    metrics["heart_rate"]["sessions"] = None
    metrics["breath_rate"]["sessions"][0]["average"] = None
    data = norm.normalize_insights(payload)["data"]
    session = util.latest_session_for_zone(data, "zone_a")
    assert session["hrv"] == {}
    assert session["heart_rate"] == {}
    assert session["breath_rate"]["average"] is None


def test_no_personal_details_or_epochs_survive():
    text = json.dumps(norm.normalize_insights(fx.insights()))
    for secret in ("example.com", "Ownerby", fx.OWNER_ID, fx.SERIAL, "values"):
        assert secret not in text


@pytest.mark.parametrize("bad", [None, {}, {"granularities": {"day": None}}])
def test_bad_insights_are_rejected(bad):
    with pytest.raises(norm.UnexpectedShape):
        norm.normalize_insights(bad)


def test_account_without_nights_is_empty_not_an_error():
    payload = {"granularities": {"day": {"range": {"count": 0}}}}
    assert norm.normalize_insights(payload) == {"data": {}, "overview": {}}


def test_anchor_only_when_the_bed_is_ahead_of_pacific_time():
    pacific = date(2026, 12, 3)
    assert norm.insights_anchor(date(2026, 12, 4), pacific) == "2026-12-04"
    assert norm.insights_anchor(date(2026, 12, 3), pacific) is None
    assert norm.insights_anchor(date(2026, 12, 2), pacific) is None
