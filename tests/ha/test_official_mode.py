"""Official-API mode inside a real Home Assistant."""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.orion_sleep.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests import official_fixtures as fx

from .conftest import DOMAIN, KEY, PARTNER_KEY, make_entry, setup
from .registry import identity

# Written by the unmodified code of commit e53404d with these same fake clouds.
BEFORE = json.loads(
    pathlib.Path(__file__).with_name("identity_e53404d.json").read_text()
)
BEFORE_STATES = BEFORE.pop("states")

LIVE = f"/v1/devices/{fx.DEVICE_ID}"
CLIMATE_A = "climate.side_a_bed_climate_zone_a"
HR_A = "sensor.side_a_heart_rate_zone_a"
HR_B = "sensor.side_b_heart_rate_zone_b"
LED = "number.invented_bed_led_brightness"
CONNECTION = "sensor.invented_bed_live_connection"
LIVE_CONTROLS = {
    CLIMATE_A,
    "climate.side_b_bed_climate_zone_b",
    "switch.invented_bed_power",
    "switch.invented_bed_away_mode",
    LED,
}
# Controls go through the app API, so these must never be unavailable.
CONTROLS = LIVE_CONTROLS | {
    "button.invented_bed_reboot",
    "switch.invented_bed_sleep_schedule",
    "number.invented_bed_bedtime_temperature_offset",
    "number.invented_bed_asleep_phase_1_offset",
    "number.invented_bed_asleep_phase_2_offset",
    "number.invented_bed_wake_up_temperature_offset",
}


@pytest.fixture(autouse=True)
def _frozen(freezer):
    """A fixed evening; later than the fixtures' nights."""
    freezer.move_to("2026-12-03T20:00:00+00:00")


async def advance(hass, freezer, seconds, step=15):
    """Let time pass the way it does in real life: in small steps."""
    for _ in range(int(seconds / step)):
        freezer.tick(timedelta(seconds=step))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


def states(hass) -> dict:
    return {s.entity_id: s.state for s in hass.states.async_all()}


def state(hass, entity_id) -> str:
    return hass.states.get(entity_id).state


def issues(hass) -> set[str]:
    return {
        i.translation_key
        for i in ir.async_get(hass).issues.values()
        if i.domain == DOMAIN and i.active
    }


async def call(hass, domain, service, entity_id, **data):
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True
    )
    # With an official key, the result is read in the background.
    await hass.async_block_till_done(wait_background_tasks=True)


# ── Without a key ─────────────────────────────────────────────────────


async def test_without_key_nothing_changes(hass, clouds, ws_sync, freezer):
    entry = make_entry(hass)
    await setup(hass, entry)
    assert identity(hass, entry) == BEFORE
    assert states(hass) == BEFORE_STATES
    await advance(hass, freezer, 60)
    assert ws_sync.called
    assert clouds.official_calls() == []


async def test_without_key_a_command_refreshes_as_before(hass, clouds):
    await setup(hass, make_entry(hass))
    clouds.calls.clear()
    await call(hass, "climate", "turn_off", CLIMATE_A)
    assert [c[1] for c in clouds.calls] == [
        f"app:/v1/devices/{fx.SERIAL}/live/zones/zone_a",
        "app:/v1/devices",
        f"app:/v1/devices/{fx.SERIAL}/live",
        "app:/v1/sleep-schedules",
        "app:/v2/insights",
    ]


# ── With a key ────────────────────────────────────────────────────────


async def test_with_key_same_entities_fed_by_official_api(hass, clouds, ws_sync):
    entry = make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY)
    await setup(hass, entry)
    assert identity(hass, entry) == BEFORE
    assert not ws_sync.called
    # The app API is only asked for what the controls need.
    assert [c[1] for c in clouds.app_calls()] == [
        "app:/v1/auth/me",
        "app:/v1/sleep-schedules",
    ]

    now = states(hass)
    assert "unavailable" not in now.values()
    expected = {
        CLIMATE_A: "heat_cool",
        "climate.side_b_bed_climate_zone_b": "off",
        "switch.invented_bed_power": "on",
        "switch.invented_bed_away_mode": "off",
        "switch.invented_bed_sleep_schedule": "on",
        LED: "40",
        "number.invented_bed_bedtime_temperature_offset": "-1",
        "number.invented_bed_asleep_phase_1_offset": "-2",
        "number.invented_bed_asleep_phase_2_offset": "-3",
        "number.invented_bed_wake_up_temperature_offset": "1",
        "sensor.invented_bed_bedtime": "22:30",
        "sensor.invented_bed_wake_up_time": "06:45",
        "sensor.invented_bed_schedule_duration": "8h 15m",
        "sensor.invented_bed_bedtime_temperature": "26.0",
        "sensor.invented_bed_wake_up_temperature": "29.0",
        "sensor.invented_bed_sleep_score": "84",
        "sensor.side_a_total_sleep_time_zone_a": "6h 11m",
        "sensor.side_a_awake_time_zone_a": "12m",
        "sensor.side_a_restless_time_zone_a": "3m 36s",
        "sensor.side_a_body_movement_rate_zone_a": "3.4",
        "sensor.side_a_hrv_zone_a": "45",
        "sensor.side_a_breath_rate_zone_a": "14.5",
        HR_A: "55",
        HR_B: "66",
        "sensor.side_a_current_temperature_offset_zone_a": "-3",
        "sensor.invented_bed_sensor_1_heart_rate": "58",
        "sensor.invented_bed_sensor_2_heart_rate": "unknown",
        "sensor.invented_bed_sensor_2_breath_rate": "unknown",
        "binary_sensor.invented_bed_sensor_1_on_bed": "on",
        "binary_sensor.invented_bed_sensor_2_on_bed": "off",
        "binary_sensor.invented_bed_problem": "off",
        "binary_sensor.side_a_sleep_session_zone_a": "off",
        "sensor.invented_bed_firmware_version": "9.9.1",
        "sensor.invented_bed_wi_fi_signal": "-51",
        CONNECTION: "connected",
    }
    assert {k: now[k] for k in expected} == expected
    climate = hass.states.get(CLIMATE_A).attributes
    assert climate["temperature"] == 21.5
    assert climate["current_temperature"] == 23.0
    assert climate["hvac_action"] == "heating"


async def test_partner_side_is_unknown_without_partner_key(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, HR_A) == "55"
    assert state(hass, HR_B) == "unknown"


async def test_linked_app_partner_still_feeds_the_other_side(hass, clouds):
    partner = {"access_token": "a", "refresh_token": "r", "expires_at": 9e12}
    await setup(hass, make_entry(hass, official_api_key=KEY, partner=partner))
    assert [c[1] for c in clouds.app_calls()] == [
        "app:/v1/auth/me",
        "app:/v1/sleep-schedules",
        "app:/v2/insights",
    ]


async def test_night_in_progress(hass, clouds):
    days = clouds.insights[KEY]["granularities"]["day"]["data"]
    days["2026-12-03"]["sessions"].append(
        fx.session(
            "now",
            "zone_a",
            "2026-12-03T19:00:00Z",
            None,
            in_progress=True,
            target_date="2026-12-04",
        )
    )
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, "binary_sensor.side_a_sleep_session_zone_a") == "on"
    assert state(hass, HR_A) == "unknown"


async def test_away_follows_the_owner_not_the_partner(hass, clouds):
    """The partner stays on zone_b, which the old zone test reads as present."""
    clouds.config = fx.sleep_configuration(is_away=True)
    clouds.devices[KEY]["devices"][0]["zones"][0]["user"] = None
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, "switch.invented_bed_away_mode") == "on"


async def test_insights_request(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    query = next(q for q in clouds.queries if "count" in q)
    assert query == {
        "granularity": "day",
        "count": "8",
        "include_all_sessions": "true",
    }


async def test_bed_east_of_pacific_asks_for_its_own_date(hass, clouds, freezer):
    freezer.move_to("2026-12-04T05:30:00+00:00")  # 06:30 in Berlin, 21:30 Pacific
    clouds.devices[KEY]["devices"][0]["timezone"] = "Europe/Berlin"
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert next(q for q in clouds.queries if "count" in q)["anchor"] == "2026-12-04"


async def test_refused_anchor_falls_back_to_the_default(hass, clouds, freezer):
    freezer.move_to("2026-12-04T05:30:00+00:00")
    clouds.devices[KEY]["devices"][0]["timezone"] = "Europe/Berlin"
    answer = clouds.official

    async def refuse_anchor(method, url, data):
        if "anchor" in url.query:
            clouds.fail["/v1/insights"] = (400, {})
        try:
            return await answer(method, url, data)
        finally:
            clouds.fail.pop("/v1/insights", None)

    for mock in clouds.mocker._mocks:
        if mock.side_effect == answer:
            mock.side_effect = refuse_anchor
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, HR_A) == "55"


# ── Rhythm ────────────────────────────────────────────────────────────


async def test_live_polling_does_not_starve_the_slow_refresh(hass, clouds, freezer):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    clouds.calls.clear()
    clouds.live["led_brightness"] = 11
    await advance(hass, freezer, 15)
    assert state(hass, LED) == "11"
    assert len(clouds.official_calls()) == 1

    clouds.insights[KEY] = fx.insights("zone_a", hr=59)
    await advance(hass, freezer, 600)
    assert state(hass, HR_A) == "59"
    assert len(clouds.official_calls("/v1/insights")) == 1
    assert len(clouds.official_calls("/v1/schedules")) == 1
    assert 40 <= len(clouds.official_calls(LIVE)) <= 43


async def test_polling_stops_with_the_entry(hass, clouds, freezer):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    clouds.calls.clear()
    await advance(hass, freezer, 900)
    assert clouds.calls == []


async def test_disabled_polling_is_respected(hass, clouds, freezer):
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await setup(hass, entry)
    clouds.calls.clear()
    await advance(hass, freezer, 900)
    assert clouds.calls == []
    assert state(hass, CLIMATE_A) == "heat_cool"


# ── Control ───────────────────────────────────────────────────────────


async def test_control_uses_app_api_then_refreshes_live(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    clouds.live["zones"][0]["temp"] = 30.5
    await call(hass, "climate", "set_temperature", CLIMATE_A, temperature=30.5)
    assert clouds.app_calls() == [
        (
            "PUT",
            f"app:/v1/devices/{fx.SERIAL}/live/zones/zone_a",
            {"on": True, "temp": 30.5},
        )
    ]
    assert hass.states.get(CLIMATE_A).attributes["temperature"] == 30.5
    assert len(clouds.official_calls()) == 1  # live only
    # And once more, for a bed that was slow to react.
    clouds.live["zones"][0]["temp"] = 31
    await advance(hass, freezer, 4, step=4)
    assert hass.states.get(CLIMATE_A).attributes["temperature"] == 31
    assert all(c[1] == f"official:{LIVE}" for c in clouds.official_calls())


async def test_a_burst_of_commands_shares_its_reads(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    clouds.gate = asyncio.Event()
    commands = asyncio.gather(
        *(
            call(hass, "switch", "turn_off", "switch.invented_bed_power")
            for _ in range(10)
        )
    )
    while len(clouds.app_calls("PUT")) < 10:
        await asyncio.sleep(0)
    clouds.gate.set()
    await commands
    assert len(clouds.official_calls()) == 2  # the second began after them all
    await advance(hass, freezer, 4, step=4)
    assert len(clouds.official_calls()) == 3


async def test_away_switch_writes_to_app_and_rereads(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.config = fx.sleep_configuration(is_away=True)
    await call(hass, "switch", "turn_on", "switch.invented_bed_away_mode")
    (write,) = clouds.app_calls("POST")
    assert write[2] == {"user_id": fx.APP_OWNER_ID, "is_away": True}
    assert state(hass, "switch.invented_bed_away_mode") == "on"


# ── Problems ──────────────────────────────────────────────────────────


async def test_key_refused_while_running(hass, clouds, freezer, ws_sync):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    clouds.bad_keys.add(KEY)
    clouds.calls.clear()
    await advance(hass, freezer, 120)
    # Refused, and confirmed a minute later; a dead key is not hammered.
    assert len(clouds.official_calls()) == 2
    assert issues(hass) == {"official_key_invalid"}
    assert state(hass, CONNECTION) == "auth_failed"
    now = states(hass)
    assert {k for k, v in now.items() if v != "unavailable"} == CONTROLS | {CONNECTION}
    assert {now[k] for k in LIVE_CONTROLS} == {"unknown"}
    # The app login is left alone.
    assert entry.state is ConfigEntryState.LOADED
    assert hass.config_entries.flow.async_progress() == []
    assert not ws_sync.called

    clouds.bad_keys.clear()
    await advance(hass, freezer, 600)
    assert issues(hass) == set()
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_key_refused_at_startup_still_sets_up(hass, clouds, freezer):
    clouds.bad_keys.add(KEY)
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert identity(hass, entry) == BEFORE
    assert issues(hass) == set()  # one refusal is not enough
    await advance(hass, freezer, 75)
    assert issues(hass) == {"official_key_invalid"}
    assert hass.config_entries.flow.async_progress() == []
    # Commands still work.
    await call(hass, "button", "press", "button.invented_bed_reboot")
    assert clouds.app_calls("POST")


async def test_partner_key_refused_only_affects_the_partner(hass, clouds, freezer):
    clouds.bad_keys.add(PARTNER_KEY)
    await setup(
        hass,
        make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY),
    )
    assert issues(hass) == set()  # one refusal is not enough
    await advance(hass, freezer, 75)
    assert issues(hass) == {"official_partner_key_invalid"}
    assert state(hass, HR_A) == "55"
    assert state(hass, HR_B) == "unknown"


async def test_rate_limit_is_waited_out(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.fail["/v1"] = (429, {"Retry-After": "300"})
    clouds.calls.clear()
    await advance(hass, freezer, 285)
    assert len(clouds.official_calls()) == 1
    assert state(hass, CONNECTION) == "reconnecting"
    assert state(hass, CLIMATE_A) == "unknown"  # too old to be trusted
    assert state(hass, HR_A) == "55"  # last night has not changed
    assert issues(hass) == set()
    clouds.fail.clear()
    await advance(hass, freezer, 45)
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_rate_limited_slow_refresh_keeps_values_and_retries(
    hass, clouds, freezer
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.fail["/v1/insights"] = (503, {})
    await advance(hass, freezer, 600)
    assert state(hass, HR_A) == "55"
    clouds.fail.clear()
    clouds.insights[KEY] = fx.insights("zone_a", hr=59)
    await advance(hass, freezer, 90)  # well before the next normal refresh
    assert state(hass, HR_A) == "59"


async def test_next_slow_refresh_waits_for_retry_after(hass, clouds):
    clouds.fail["/v1/insights"] = (429, {"Retry-After": "900"})
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    interval = entry.runtime_data.update_interval
    assert timedelta(seconds=890) < interval <= timedelta(seconds=900)


async def test_short_live_outage_keeps_last_values(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.raise_for[LIVE] = TimeoutError()
    await advance(hass, freezer, 60)
    assert state(hass, CLIMATE_A) == "heat_cool"
    assert state(hass, CONNECTION) == "reconnecting"
    await advance(hass, freezer, 90)
    assert state(hass, CLIMATE_A) == "unknown"
    assert state(hass, "sensor.invented_bed_sensor_1_heart_rate") == "unavailable"


async def test_bed_offline(hass, clouds):
    clouds.live["status"]["online"] = False
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, CONNECTION) == "device_offline"


async def test_forbidden_part_is_unavailable_and_the_rest_works(hass, clouds):
    clouds.fail["/v1/insights"] = (403, {})
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    assert state(hass, HR_A) == "unavailable"
    assert state(hass, CLIMATE_A) == "heat_cool"
    # Not retried early: a 403 does not go away by itself.
    assert entry.runtime_data.update_interval == timedelta(seconds=600)


async def test_both_apis_down_at_startup_is_retried(hass, clouds):
    clouds.fail["/v1"] = (503, {})
    clouds.app_fail["/v1"] = 500
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_app_login_expired_asks_for_login_but_keeps_reading(hass, clouds):
    clouds.app_fail["/v1/auth"] = 401
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, CLIMATE_A) == "heat_cool"
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"


# ── Secrecy ───────────────────────────────────────────────────────────


async def test_diagnostics_hide_keys_and_personal_data(hass, clouds):
    entry = make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY)
    await setup(hass, entry)
    result = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(result, default=str)
    for secret in (
        KEY,
        PARTNER_KEY,
        "example.com",
        "Ownerby",
        "Partnerella",
        "Invented",
        fx.SERIAL,
        fx.DEVICE_ID,
        fx.OWNER_ID,
        fx.APP_OWNER_ID,
        fx.PARTNER_ID,
        "192.0.2.7",
        "02:00:00",
        "s-new",
        "app-access",
    ):
        assert secret not in text, secret
    assert result["reads_from"] == "official API"
    assert "22:30" in text  # still useful


async def test_keys_and_bodies_stay_out_of_logs(hass, clouds, freezer, caplog):
    caplog.set_level(logging.DEBUG)
    await setup(
        hass,
        make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY),
    )
    clouds.fail["/v1"] = (500, {})
    await advance(hass, freezer, 30)
    clouds.fail.clear()
    clouds.bad_keys |= {KEY, PARTNER_KEY}
    await advance(hass, freezer, 600)
    for secret in (KEY, PARTNER_KEY, "secret-ish"):
        assert secret not in caplog.text
