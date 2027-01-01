"""Official mode: controls keep working whatever the official API does."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.orion_sleep.api import OrionAuthError
from tests import official_fixtures as fx

from .conftest import KEY, PARTNER_KEY, make_entry, setup
from .test_official_mode import (
    CLIMATE_A,
    CONNECTION,
    CONTROLS,
    HR_A,
    HR_B,
    LED,
    LIVE,
    LIVE_CONTROLS,
    _frozen,  # noqa: F401
    advance,
    call,
    issues,
    state,
    states,
)

CLIMATE_B = "climate.side_b_bed_climate_zone_b"
POWER = "switch.invented_bed_power"
AWAY = "switch.invented_bed_away_mode"
SCHEDULE = "switch.invented_bed_sleep_schedule"
REBOOT = "button.invented_bed_reboot"
BEDTIME = "sensor.invented_bed_bedtime"
PHASE_1 = "number.invented_bed_asleep_phase_1_offset"
SCHEDULE_CONTROLS = {
    SCHEDULE,
    "number.invented_bed_bedtime_temperature_offset",
    PHASE_1,
    "number.invented_bed_asleep_phase_2_offset",
    "number.invented_bed_wake_up_temperature_offset",
}
LIVE_URL = f"app:/v1/devices/{fx.SERIAL}/live"
ACTION_URL = f"app:/v1/devices/{fx.DEVICE_ID}/action"
AWAY_URL = "app:/v1/sleep-configurations/user-away"


def refuse(clouds):
    clouds.bad_keys.add(KEY)


def forbid(clouds):
    clouds.fail["/v1"] = (403, {})


def outage(clouds):
    clouds.fail["/v1"] = (503, {})


def unreachable(clouds):
    clouds.raise_for["/v1"] = TimeoutError()


def writes(clouds) -> list:
    """Commands sent to the app API since ``calls`` was cleared."""
    return [c for c in clouds.app_calls() if c[0].upper() != "GET"]


def reauth_flows(hass) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == "reauth"
    ]


# ── Controls do not depend on the official API ────────────────────────


@pytest.mark.parametrize("problem", [refuse, forbid, outage, unreachable])
@pytest.mark.parametrize("from_startup", [True, False])
async def test_controls_work_without_the_official_api(
    hass, clouds, freezer, problem, from_startup
):
    if from_startup:
        problem(clouds)
    await setup(hass, make_entry(hass, official_api_key=KEY))
    problem(clouds)
    await advance(hass, freezer, 2100)  # past every limit on old values

    now = states(hass)
    assert {now[k] for k in LIVE_CONTROLS} == {"unknown"}
    climate = hass.states.get(CLIMATE_A).attributes
    for reading in ("temperature", "current_temperature", "hvac_action"):
        assert climate.get(reading) is None
    assert {k for k, v in now.items() if v != "unavailable"} == CONTROLS | {CONNECTION}
    assert issues(hass) == ({"official_key_invalid"} if problem is refuse else set())

    off = [{"id": zone, "on": False} for zone in ("zone_a", "zone_b")]
    for service, entity, data, method, url, body in (
        (
            "climate.set_temperature",
            CLIMATE_A,
            {"temperature": 30.5},
            "PUT",
            f"{LIVE_URL}/zones/zone_a",
            {"on": True, "temp": 30.5},
        ),
        (
            "climate.turn_off",
            CLIMATE_B,
            {},
            "PUT",
            f"{LIVE_URL}/zones/zone_b",
            {"on": False},
        ),
        ("switch.turn_off", POWER, {}, "PUT", LIVE_URL, {"zones": off}),
        (
            "number.set_value",
            LED,
            {"value": 30},
            "POST",
            ACTION_URL,
            {"action": "device_led_brightness", "value": 30},
        ),
        (
            "switch.turn_on",
            AWAY,
            {},
            "POST",
            AWAY_URL,
            {"user_id": fx.APP_OWNER_ID, "is_away": True},
        ),
        ("button.press", REBOOT, {}, "POST", ACTION_URL, {"action": "device_reboot"}),
    ):
        clouds.calls.clear()
        await call(hass, *service.split("."), entity, **data)
        assert writes(clouds) == [(method, url, body)], service


async def test_power_switch_works_when_the_bed_list_is_lost(hass, clouds, freezer):
    """An empty official list and a failing app list leave no bed to look up."""
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.devices[KEY]["devices"] = []
    clouds.app_fail["/v1/devices"] = 500
    await advance(hass, freezer, 615)
    clouds.app_fail.clear()
    clouds.calls.clear()
    await call(hass, "switch", "turn_off", POWER)
    assert [w[1] for w in writes(clouds)] == [LIVE_URL]


@pytest.mark.parametrize("entity", [POWER, AWAY, SCHEDULE, CLIMATE_A])
async def test_toggle_of_an_unknown_state_is_refused(hass, clouds, freezer, entity):
    """Home Assistant would pick a direction: away on, or the bed on or off."""
    await setup(hass, make_entry(hass, official_api_key=KEY))
    outage(clouds)
    clouds.app_fail["/v1/sleep-schedules"] = 500
    await advance(hass, freezer, 2100)
    clouds.calls.clear()
    with pytest.raises(HomeAssistantError, match="not known"):
        await call(hass, entity.partition(".")[0], "toggle", entity)
    assert writes(clouds) == []


async def test_toggle_of_a_known_state_works(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    await call(hass, "switch", "toggle", AWAY)
    await call(hass, "climate", "toggle", CLIMATE_A)
    assert [w[2] for w in writes(clouds)] == [
        {"user_id": fx.APP_OWNER_ID, "is_away": True},
        {"on": False},
    ]


async def test_away_is_not_guessed_from_the_bed_list(hass, clouds):
    clouds.fail["/v1/sleep-configuration"] = (503, {})
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, AWAY) == "unknown"
    assert state(hass, CLIMATE_A) == "heat_cool"


# ── An "on" that was not confirmed recently ───────────────────────────


@pytest.mark.parametrize(
    ("seconds", "sent"), [(15, {"on": True, "temp": 30.5}), (0, {"temp": 30.5})]
)
async def test_set_temperature_after_a_failed_live_read(
    hass, clouds, freezer, seconds, sent
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    outage(clouds)
    await advance(hass, freezer, seconds)
    assert state(hass, CLIMATE_A) == "heat_cool"  # the last value is still shown
    clouds.calls.clear()
    await call(hass, "climate", "set_temperature", CLIMATE_A, temperature=30.5)
    assert [w[2] for w in writes(clouds)] == [sent]


async def test_set_temperature_without_a_recent_reading(hass, clouds, freezer):
    """Nothing fails, but with polling disabled the reading just gets old."""
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await setup(hass, entry)
    await advance(hass, freezer, 60)
    clouds.calls.clear()
    await call(hass, "climate", "set_temperature", CLIMATE_A, temperature=30.5)
    assert [w[2] for w in writes(clouds)] == [{"on": True, "temp": 30.5}]


# ── Refused keys ──────────────────────────────────────────────────────


async def test_single_401_changes_nothing(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    refuse(clouds)
    await advance(hass, freezer, 15)
    assert len(clouds.official_calls()) == 1
    clouds.bad_keys.clear()
    clouds.live["led_brightness"] = 11
    for _ in range(4):
        assert state(hass, CLIMATE_A) == "heat_cool"
        assert issues(hass) == set()
        await advance(hass, freezer, 15)
    assert state(hass, LED) == "11"
    clouds.calls.clear()
    await advance(hass, freezer, 30)
    assert len(clouds.official_calls(LIVE)) == 2  # back to the normal rhythm


async def test_recovered_key_is_noticed_before_the_slow_refresh(hass, clouds, freezer):
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(entry, options={"scan_interval": 3600})
    await setup(hass, entry)
    refuse(clouds)
    await advance(hass, freezer, 90)
    assert issues(hass) == {"official_key_invalid"}
    assert state(hass, HR_A) == "unavailable"
    clouds.calls.clear()
    await advance(hass, freezer, 1200)
    assert 3 <= len(clouds.official_calls()) <= 5  # modest
    clouds.bad_keys.clear()
    await advance(hass, freezer, 330)
    assert issues(hass) == set()
    assert state(hass, HR_A) == "55"
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_outage_during_confirmation_does_not_condemn_the_key(
    hass, clouds, freezer
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    refuse(clouds)
    await advance(hass, freezer, 15)
    clouds.bad_keys.clear()
    outage(clouds)
    await advance(hass, freezer, 180)
    assert issues(hass) == set()
    assert state(hass, CLIMATE_A) == "unknown"  # not shown as current for ever
    clouds.fail.clear()
    await advance(hass, freezer, 30)
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_403_shows_that_the_key_itself_is_accepted(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    refuse(clouds)
    await advance(hass, freezer, 90)
    assert issues(hass) == {"official_key_invalid"}
    clouds.bad_keys.clear()
    forbid(clouds)
    await advance(hass, freezer, 330)
    assert issues(hass) == set()
    clouds.fail.clear()
    await advance(hass, freezer, 15)  # so live polling had resumed
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_refused_key_with_polling_disabled(hass, clouds, freezer):
    """One retry, so that the user is told; polling stays off otherwise."""
    refuse(clouds)
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await setup(hass, entry)
    await advance(hass, freezer, 75)
    assert issues(hass) == {"official_key_invalid"}
    clouds.calls.clear()
    await advance(hass, freezer, 900)
    assert clouds.calls == []


async def test_key_retries_honour_retry_after(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    refuse(clouds)
    await advance(hass, freezer, 90)
    clouds.bad_keys.clear()
    clouds.fail["/v1"] = (429, {"Retry-After": "900"})
    await advance(hass, freezer, 300)
    clouds.calls.clear()
    await advance(hass, freezer, 780)
    assert clouds.official_calls() == []
    clouds.fail.clear()
    await advance(hass, freezer, 180)
    assert state(hass, CLIMATE_A) == "heat_cool"
    assert issues(hass) == set()


async def test_401_for_one_part_only_is_not_a_refused_key(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.fail["/v1/insights"] = (401, {})
    await advance(hass, freezer, 2400)
    assert issues(hass) == set()
    assert state(hass, CLIMATE_A) == "heat_cool"
    assert state(hass, BEDTIME) == "22:30"
    assert state(hass, HR_A) == "unavailable"


async def test_single_401_for_the_partner_keeps_the_values(hass, clouds, freezer):
    await setup(
        hass,
        make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY),
    )
    clouds.bad_keys.add(PARTNER_KEY)
    await advance(hass, freezer, 600)
    assert state(hass, HR_B) == "66"
    assert issues(hass) == set()
    clouds.bad_keys.clear()
    await advance(hass, freezer, 75)
    assert state(hass, HR_B) == "66"
    assert issues(hass) == set()


async def test_late_answer_after_unload_raises_no_notice(hass, clouds, freezer):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    refuse(clouds)
    await advance(hass, freezer, 15)
    unreachable(clouds)  # leaves the confirmation open, so the next 401 counts
    await advance(hass, freezer, 75)
    clouds.raise_for.clear()

    clouds.gate = asyncio.Event()
    clouds.calls.clear()
    reader = entry.runtime_data.official
    late = hass.async_create_background_task(reader.async_poll_live(), "late read")
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(clouds.official_calls()) == 1
    await hass.config_entries.async_unload(entry.entry_id)
    clouds.gate.set()
    await late
    assert issues(hass) == set()
    clouds.calls.clear()
    await advance(hass, freezer, 900)
    assert clouds.calls == []


async def test_repair_notices_are_withdrawn_on_unload(hass, clouds, freezer):
    clouds.bad_keys |= {KEY, PARTNER_KEY}
    entry = make_entry(hass, official_api_key=KEY, official_partner_api_key=PARTNER_KEY)
    await setup(hass, entry)
    await advance(hass, freezer, 75)
    assert issues(hass) == {"official_key_invalid", "official_partner_key_invalid"}
    await hass.config_entries.async_unload(entry.entry_id)
    assert issues(hass) == set()


# ── Schedule controls use the app API for reading and writing ─────────


async def test_offsets_show_and_write_the_same_app_day(hass, clouds):
    clouds.app_today |= {"day": 2, "phase_1_temp": 32.0, "bedtime_is_active": False}
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, PHASE_1) == "3"
    assert state(hass, SCHEDULE) == "off"
    # The read-only sensors stay on the official night.
    assert state(hass, BEDTIME) == "22:30"
    attributes = hass.states.get("sensor.invented_bed_bedtime_temperature").attributes
    assert attributes["phase_1_temp"] == 24.5

    # A new day at Orion does not redirect a write for the day on screen.
    clouds.app_today |= {"day": 3, "phase_1_temp": 30.5}
    clouds.calls.clear()
    await call(hass, "number", "set_value", PHASE_1, value=1)
    assert [w[2] for w in writes(clouds)] == [
        {"schedules": [{"day": 2, "phase_1_temp": 29.0}]}
    ]
    assert state(hass, PHASE_1) == "2"


async def test_schedule_switch_follows_the_app(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    clouds.app_today["bedtime_is_active"] = False
    await call(hass, "switch", "turn_off", SCHEDULE)
    assert [w[2] for w in writes(clouds)] == [{"enabled": False}]
    assert state(hass, SCHEDULE) == "off"


@pytest.mark.parametrize("from_startup", [True, False])
async def test_failed_app_schedule_only_affects_its_own_controls(
    hass, clouds, freezer, from_startup
):
    if from_startup:
        clouds.app_fail["/v1/sleep-schedules"] = 500
    await setup(hass, make_entry(hass, official_api_key=KEY))
    before = states(hass)
    clouds.app_fail["/v1/sleep-schedules"] = 500
    if not from_startup:
        await advance(hass, freezer, 900)
        assert states(hass) == before  # a few missed reads change nothing
    await advance(hass, freezer, 2100)
    now = states(hass)
    assert {now[k] for k in SCHEDULE_CONTROLS} == {"unknown"}
    assert "unavailable" not in now.values()
    others = now.keys() - SCHEDULE_CONTROLS
    assert {k: now[k] for k in others} == {k: before[k] for k in others}
    clouds.calls.clear()
    with pytest.raises(HomeAssistantError, match="schedule"):
        await call(hass, "number", "set_value", PHASE_1, value=1)
    assert writes(clouds) == []


async def test_malformed_app_schedule_does_not_break_readings(hass, clouds):
    answer = clouds.app

    async def app(method, url, data):
        response = await answer(method, url, data)
        if url.path == "/v1/sleep-schedules":
            response._response = b'["nonsense"]'
        return response

    replace_app(clouds, answer, app)
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, CLIMATE_A) == "heat_cool"
    assert state(hass, HR_A) == "55"
    assert state(hass, PHASE_1) == "unknown"


async def test_schedule_controls_survive_a_refused_official_key(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    refuse(clouds)
    await advance(hass, freezer, 2100)
    assert state(hass, PHASE_1) == "-2"
    assert state(hass, SCHEDULE) == "on"
    clouds.calls.clear()
    await call(hass, "number", "set_value", PHASE_1, value=2)
    assert [w[2] for w in writes(clouds)] == [
        {"schedules": [{"day": 4, "phase_1_temp": 30.5}]}
    ]


# ── App user id ───────────────────────────────────────────────────────


async def test_missing_user_id_is_retried_early_and_never_sent(hass, clouds, freezer):
    clouds.app_fail["/v1/auth/me"] = 500
    await setup(hass, make_entry(hass, official_api_key=KEY))
    assert state(hass, CLIMATE_A) == "heat_cool"
    clouds.calls.clear()
    for domain, service, entity, data in (
        ("switch", "turn_on", AWAY, {}),
        ("switch", "turn_off", AWAY, {}),
        ("switch", "turn_off", SCHEDULE, {}),
        ("number", "set_value", PHASE_1, {"value": 1}),
    ):
        with pytest.raises(HomeAssistantError, match="account"):
            await call(hass, domain, service, entity, **data)
    assert writes(clouds) == []

    clouds.app_fail.clear()
    await advance(hass, freezer, 75)
    assert state(hass, PHASE_1) == "-2"
    await call(hass, "switch", "turn_on", AWAY)
    assert [w[2] for w in writes(clouds)] == [
        {"user_id": fx.APP_OWNER_ID, "is_away": True}
    ]


# ── App login ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("service", "entity", "data"),
    [
        ("climate.set_temperature", CLIMATE_A, {"temperature": 30}),
        ("climate.set_hvac_mode", CLIMATE_A, {"hvac_mode": "off"}),
        ("climate.turn_on", CLIMATE_A, {}),
        ("climate.turn_off", CLIMATE_A, {}),
        ("switch.turn_off", POWER, {}),
        ("switch.turn_on", AWAY, {}),
        ("switch.turn_on", SCHEDULE, {}),
        ("switch.turn_off", SCHEDULE, {}),
        ("number.set_value", PHASE_1, {"value": 1}),
        ("number.set_value", LED, {"value": 1}),
        ("button.press", REBOOT, {}),
    ],
)
async def test_revoked_app_session_found_by_a_command(
    hass, clouds, service, entity, data
):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    clouds.app_fail["/v1"] = 401
    with pytest.raises(HomeAssistantError, match="sign in again"):
        await call(hass, *service.split("."), entity, **data)
    await hass.async_block_till_done()
    assert len(reauth_flows(hass)) == 1
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, CLIMATE_A) == "heat_cool"


async def test_revoked_app_session_found_by_the_schedule_read(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.app_fail["/v1/sleep-schedules"] = 401
    await advance(hass, freezer, 1500)
    assert len(reauth_flows(hass)) == 1
    assert state(hass, CLIMATE_A) == "heat_cool"
    assert state(hass, HR_A) == "55"


async def test_without_key_a_refused_command_fails_as_before(hass, clouds):
    await setup(hass, make_entry(hass))
    clouds.app_fail["/v1/devices"] = 401
    with pytest.raises(OrionAuthError):
        await call(hass, "climate", "turn_off", CLIMATE_A)


def replace_app(clouds, old, new) -> None:
    for mock in clouds.mocker._mocks:
        if mock.side_effect == old:
            mock.side_effect = new


async def test_app_login_is_kept_alive(hass, clouds, freezer, monkeypatch):
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "expires_at": time.time() + 900}
    )
    answer = clouds.app

    async def app(method, url, data):
        response = await answer(method, url, data)
        if url.path == "/v1/auth/refresh":
            response._response = (
                b'{"access_token": "n1", "refresh_token": "n2", "expires_at": 9e12}'
            )
        return response

    replace_app(clouds, answer, app)
    await setup(hass, entry)
    assert entry.data["access_token"] == "app-access"

    # Every app call renews an expiring token by itself. Take the schedule read
    # out, so that only the keep-alive is left.
    async def no_schedules():
        return {}

    client = entry.runtime_data.api_client
    monkeypatch.setattr(client, "get_sleep_schedules", no_schedules)
    await advance(hass, freezer, 1215)
    assert entry.data["access_token"] == "n1"
    assert entry.data["refresh_token"] == "n2"


# ── Rhythm and ageing ─────────────────────────────────────────────────


async def test_slow_values_expire(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    for path in ("/v1/insights", "/v1/schedules"):
        clouds.fail[path] = (503, {})
    await advance(hass, freezer, 1740)
    assert state(hass, HR_A) == "55"
    assert state(hass, BEDTIME) == "22:30"
    await advance(hass, freezer, 120)
    assert state(hass, HR_A) == "unavailable"
    assert state(hass, BEDTIME) == "unavailable"


async def test_retries_back_off_up_to_the_polling_interval(hass, clouds):
    clouds.fail["/v1/insights"] = (503, {})
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    waits = []
    for _ in range(5):
        waits.append(coordinator.update_interval)
        await coordinator.async_refresh()
    assert waits == [timedelta(seconds=s) for s in (60, 120, 240, 480, 600)]
    clouds.fail.clear()
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=600)
    clouds.fail["/v1/insights"] = (503, {})
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=60)


async def test_slow_live_reads_do_not_pile_up(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    clouds.gate = asyncio.Event()
    for _ in range(4):
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    clouds.gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(clouds.official_calls(LIVE)) == 1


async def test_led_brightness_is_sent_to_the_device_id(hass, clouds):
    """The action endpoint takes the id; the live endpoints take the serial."""
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    await call(hass, "number", "set_value", LED, value=25)
    assert writes(clouds) == [
        ("POST", ACTION_URL, {"action": "device_led_brightness", "value": 25})
    ]
