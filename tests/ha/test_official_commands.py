"""Official mode: what is shown, sent and read around a command."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests import official_fixtures as fx

from .conftest import KEY, make_entry, setup
from .test_official_controls import (
    AWAY,
    CLIMATE_B,
    LIVE_URL,
    PHASE_1,
    POWER,
    SCHEDULE,
    SCHEDULE_CONTROLS,
    outage,
    refuse,
    writes,
)
from .test_official_mode import (
    CLIMATE_A,
    HR_A,
    LED,
    LIVE,
    _frozen,  # noqa: F401
    advance,
    call,
    state,
    states,
)

AWAY_READ = "/v1/sleep-configuration"
SCHEDULE_READ = "/v1/sleep-schedules"
SENSOR_HR = "sensor.invented_bed_sensor_1_heart_rate"
OFFSETS = SCHEDULE_CONTROLS - {SCHEDULE}


async def settle():
    for _ in range(300):
        await asyncio.sleep(0)


async def send(hass, service, entity, **data):
    """Call a service that must return although reads are still hanging."""
    task = hass.async_create_background_task(
        hass.services.async_call(
            *service.split("."), {"entity_id": entity, **data}, blocking=True
        ),
        "service call",
    )
    await settle()
    if not task.done():
        task.cancel()
        pytest.fail(f"{service} waits for a reading")
    task.result()


async def pass_time(hass, freezer, seconds):
    """Let time pass without waiting for reads that hang."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await settle()


def record(hass, entity) -> list[str]:
    seen = []

    @callback
    def on_change(event):
        if event.data["entity_id"] == entity:
            seen.append(event.data["new_state"].state)

    hass.bus.async_listen("state_changed", on_change)
    return seen


def hold_one_read(clouds, path, then=lambda: None) -> tuple[asyncio.Event, list]:
    """Hold back the next answer for ``path``; call ``then`` once it is given."""
    release, started = asyncio.Event(), []

    def wrap(answer):
        async def wrapped(method, url, data):
            if url.path != path or method.upper() != "GET" or started:
                return await answer(method, url, data)
            started.append(path)
            response = await answer(method, url, data)
            await release.wait()
            then()
            return response

        return wrapped

    for mock in clouds.mocker._mocks:
        mock.side_effect = wrap(mock.side_effect)
    return release, started


def no_more_reads(clouds):
    outage(clouds)
    clouds.app_read_fail = True


# ── An old reading does not survive a command ─────────────────────────


@pytest.mark.parametrize(
    ("service", "entity", "data", "affected"),
    [
        ("switch.turn_on", AWAY, {}, {AWAY, POWER, CLIMATE_A, CLIMATE_B}),
        ("switch.turn_off", POWER, {}, {POWER, CLIMATE_A, CLIMATE_B}),
        ("climate.turn_off", CLIMATE_A, {}, {POWER, CLIMATE_A}),
        ("climate.set_temperature", CLIMATE_B, {"temperature": 30}, {POWER, CLIMATE_B}),
        ("number.set_value", LED, {"value": 5}, {LED}),
        ("switch.turn_off", SCHEDULE, {}, SCHEDULE_CONTROLS),
        ("number.set_value", PHASE_1, {"value": 2}, SCHEDULE_CONTROLS),
    ],
)
async def test_state_is_unknown_after_a_command_until_it_is_read(
    hass, clouds, freezer, service, entity, data, affected
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    before = states(hass)
    no_more_reads(clouds)
    await call(hass, *service.split("."), entity, **data)
    now = states(hass)
    assert {now[k] for k in affected} == {"unknown"}
    others = before.keys() - affected - {"sensor.invented_bed_live_connection"}
    assert {k: now[k] for k in others} == {k: before[k] for k in others}
    if CLIMATE_A in affected:
        attributes = hass.states.get(CLIMATE_A).attributes
        assert attributes["temperature"] is None
        assert attributes.get("hvac_action") is None
        assert attributes["current_temperature"] == 23.0  # measured, not commanded

    clouds.fail.clear()
    clouds.app_read_fail = False
    await advance(hass, freezer, 195)
    assert states(hass) == before


async def test_redundant_away_off_also_drops_the_old_reading(hass, clouds):
    """Orion answers 400 if nobody is away, so an old "away" is wrong."""
    clouds.config = fx.sleep_configuration(is_away=True)
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    assert state(hass, AWAY) == "on"
    no_more_reads(clouds)

    from custom_components.orion_sleep.api import OrionApiError

    async def already_back(**_kwargs):
        raise OrionApiError("400 User has no previous device to return to")

    entry.runtime_data.api_client.set_user_away = already_back
    await call(hass, "switch", "turn_off", AWAY)
    assert state(hass, AWAY) == "unknown"


async def test_failed_command_keeps_the_reading(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    outage(clouds)
    clouds.app_fail["/v1/devices"] = 500
    with pytest.raises(Exception):  # noqa: B017, PT011
        await call(hass, "switch", "turn_off", POWER)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, POWER) == "on"


async def test_state_is_unknown_after_a_command_while_the_key_rests(
    hass, clouds, freezer
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    refuse(clouds)
    await advance(hass, freezer, 15)
    assert state(hass, POWER) == "on"
    await call(hass, "switch", "turn_off", POWER)
    assert state(hass, POWER) == "unknown"


@pytest.mark.parametrize(
    ("path", "service", "entity", "data"),
    [
        (LIVE, "switch.turn_off", POWER, {}),
        (AWAY_READ, "switch.turn_on", AWAY, {}),
        (SCHEDULE_READ, "number.set_value", PHASE_1, {"value": 2}),
    ],
)
async def test_read_in_flight_during_a_command_is_not_newer(
    hass, clouds, path, service, entity, data
):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    release, started = hold_one_read(clouds, path, lambda: no_more_reads(clouds))
    hass.async_create_background_task(entry.runtime_data.async_refresh(), "refresh")
    await settle()
    assert started
    await send(hass, service, entity, **data)
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entity) == "unknown"


@pytest.mark.parametrize("in_flight", [True, False])
async def test_no_flicker_in_normal_operation(hass, clouds, in_flight):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    seen = record(hass, POWER)
    if in_flight:
        release, started = hold_one_read(clouds, LIVE)
        reader = entry.runtime_data.official
        hass.async_create_background_task(reader.async_poll_live(), "tick")
        await settle()
        assert started
    for zone in clouds.live["zones"]:
        zone["on"] = False
    await send(hass, "switch.turn_off", POWER)
    if in_flight:
        release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert seen == ["off"]


async def test_no_flicker_between_two_quick_commands(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    seen = record(hass, LED)
    clouds.live["led_brightness"] = 10
    await call(hass, "number", "set_value", LED, value=10)
    clouds.live["led_brightness"] = 20
    await call(hass, "number", "set_value", LED, value=20)
    await pass_time(hass, freezer, 3)
    assert seen == ["10", "20"]


async def test_hanging_read_does_not_keep_the_old_state_on_show(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.gate = asyncio.Event()
    await send(hass, "switch.turn_on", AWAY)
    assert state(hass, AWAY) == "off"  # given a moment, to avoid flicker
    await pass_time(hass, freezer, 5)
    assert state(hass, AWAY) == "unknown"
    clouds.config = fx.sleep_configuration(is_away=True)
    clouds.gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, AWAY) == "on"


# ── set_temperature always switches on ────────────────────────────────


@pytest.mark.parametrize("situation", ["just sent", "api behind", "key rests", "on"])
async def test_set_temperature_never_leaves_a_side_off(
    hass, clouds, freezer, situation
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    if situation == "key rests":
        refuse(clouds)
        await advance(hass, freezer, 15)
    if situation != "on":  # the official API keeps reporting "on" here
        await call(hass, "switch", "turn_off", POWER)
    if situation == "api behind":
        await advance(hass, freezer, 12, step=3)
        assert state(hass, CLIMATE_A) == "heat_cool"
    clouds.calls.clear()
    await call(hass, "climate", "set_temperature", CLIMATE_A, temperature=30.5)
    assert [w[2] for w in writes(clouds)] == [{"on": True, "temp": 30.5}]


# ── Commands return at once ───────────────────────────────────────────

COMMANDS = [
    ("switch.turn_on", AWAY, {}),
    ("switch.turn_off", SCHEDULE, {}),
    ("number.set_value", PHASE_1, {"value": 2}),
    ("climate.turn_off", CLIMATE_A, {}),
    ("switch.turn_off", POWER, {}),
    ("number.set_value", LED, {"value": 2}),
]


@pytest.mark.parametrize(("service", "entity", "data"), COMMANDS)
async def test_command_returns_while_the_official_api_hangs(
    hass, clouds, freezer, caplog, service, entity, data
):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    clouds.gate = asyncio.Event()
    clouds.calls.clear()
    await send(hass, service, entity, **data)
    assert len(writes(clouds)) == 1
    assert len(clouds.official_calls()) == 1  # the refresh did start

    await hass.config_entries.async_unload(entry.entry_id)
    await settle()
    assert not [t for t in asyncio.all_tasks() if "orion_sleep" in t.get_name()]
    clouds.gate.set()
    clouds.calls.clear()
    await advance(hass, freezer, 900)
    assert clouds.calls == []
    assert "ERROR" not in caplog.text


async def test_repeated_commands_do_not_overlap_their_reads(hass, clouds, freezer):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.gate = asyncio.Event()
    clouds.calls.clear()
    for _ in range(3):
        await send(hass, "switch.turn_on", AWAY)
        await pass_time(hass, freezer, 11)
    assert len(clouds.official_calls("/v1/devices")) == 1
    clouds.config = fx.sleep_configuration(is_away=True)
    clouds.gate.set()
    await advance(hass, freezer, 30, step=5)
    assert state(hass, AWAY) == "on"
    # The held refresh and the two that the last command asked for, no more.
    assert len(clouds.official_calls("/v1/devices")) == 3


@pytest.mark.parametrize(
    ("entity", "path", "seconds"), [(AWAY, "/v1/devices", 9), (POWER, LIVE, 2)]
)
async def test_repeated_commands_leave_time_between_reads(
    hass, clouds, freezer, entity, path, seconds
):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    for _ in range(seconds):
        await call(hass, "switch", "turn_on", entity)
        await pass_time(hass, freezer, 1)
    assert len(clouds.official_calls(path)) == 1


@pytest.mark.parametrize(("service", "entity", "data"), COMMANDS)
async def test_second_read_is_dropped_on_unload(
    hass, clouds, freezer, service, entity, data
):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    await call(hass, *service.split("."), entity, **data)
    await hass.config_entries.async_unload(entry.entry_id)
    clouds.calls.clear()
    await advance(hass, freezer, 30, step=3)
    assert clouds.calls == []


async def test_offsets_can_be_set_together(hass, clouds):
    """The day to write stays known while the first write is being read back."""
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    release, started = hold_one_read(clouds, SCHEDULE_READ)
    for entity in sorted(OFFSETS):
        await send(hass, "number.set_value", entity, value=1)
    assert started
    assert [w[2]["schedules"][0]["day"] for w in writes(clouds)] == [4] * 4
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_unexpected_error_in_a_background_read(hass, clouds, freezer, caplog):
    entry = make_entry(hass, official_api_key=KEY)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    await setup(hass, entry)
    clouds.raise_for[LIVE] = RuntimeError("invented")
    await call(hass, "switch", "turn_off", POWER)
    assert "after a command failed" in caplog.text
    assert "never retrieved" not in caplog.text
    assert state(hass, POWER) == "unknown"
    clouds.raise_for.clear()
    await advance(hass, freezer, 3, step=3)  # the second read still comes
    assert state(hass, POWER) == "on"
    assert state(hass, HR_A) == "55"


async def test_sensors_are_not_affected_by_a_command(hass, clouds):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    no_more_reads(clouds)
    await call(hass, "switch", "turn_off", POWER)
    assert state(hass, SENSOR_HR) == "58"


# ── Power with an incomplete bed list ─────────────────────────────────


@pytest.mark.parametrize("missing", ["serial_number", "zones", "zone id", "both"])
async def test_power_uses_what_was_known_at_setup(hass, clouds, freezer, missing):
    await setup(hass, make_entry(hass, official_api_key=KEY))
    bed = clouds.devices[KEY]["devices"][0]
    if missing in ("serial_number", "both"):
        del bed["serial_number"]
    if missing in ("zones", "both"):
        del bed["zones"]
    if missing == "zone id":
        del bed["zones"][1]["id"]
    await advance(hass, freezer, 615)
    clouds.calls.clear()
    await call(hass, "switch", "turn_off", POWER)
    off = [{"id": zone, "on": False} for zone in ("zone_a", "zone_b")]
    assert writes(clouds) == [("PUT", LIVE_URL, {"zones": off})]


@pytest.mark.parametrize("missing", ["serial_number", "zones"])
async def test_power_says_so_when_there_is_nothing_to_send(hass, clouds, missing):
    del clouds.devices[KEY]["devices"][0][missing]
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.calls.clear()
    with pytest.raises(HomeAssistantError, match="serial number or its sides"):
        await call(hass, "switch", "turn_off", POWER)
    assert writes(clouds) == []
