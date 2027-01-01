"""Official mode: scripts can build on the state right after a command.

These run with a real clock and a small network delay, against invented clouds
in which a command to the app API changes what both APIs report.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from homeassistant.core import Context
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
from homeassistant.setup import async_setup_component

from custom_components.orion_sleep import official_reader
from tests import official_fixtures as fx

from .conftest import KEY, make_entry, setup

CLIMATE_A = "climate.side_a_bed_climate_zone_a"
POWER = "switch.invented_bed_power"
AWAY = "switch.invented_bed_away_mode"
SCHEDULE = "switch.invented_bed_sleep_schedule"
PHASE_1 = "number.invented_bed_asleep_phase_1_offset"
LED = "number.invented_bed_led_brightness"
DELAY = 0.05

COMMANDS = [
    ("switch.turn_on", AWAY, {}, "on"),
    ("switch.turn_off", SCHEDULE, {}, "off"),
    ("number.set_value", PHASE_1, {"value": 2}, "2"),
    ("climate.turn_off", CLIMATE_A, {}, "off"),
    ("switch.turn_off", POWER, {}, "off"),
    ("number.set_value", LED, {"value": 2}, "2"),
]


@pytest.fixture
async def bed(hass, clouds):
    """A set-up entry whose clouds obey commands and take time to answer."""
    answer = clouds.app

    async def app(method, url, data):
        response = await answer(method, url, data)
        if method.upper() != "GET":
            obey(clouds, url.path, data)
        return response

    for mock in clouds.mocker._mocks:
        if mock.side_effect == answer:
            mock.side_effect = app
    await setup(hass, make_entry(hass, official_api_key=KEY))
    clouds.delay = DELAY
    clouds.calls.clear()
    return clouds


def obey(clouds, path, data) -> None:
    zones = {z["id"]: z for z in clouds.live["zones"]}
    if path.endswith("/live"):
        for zone in data["zones"]:
            zones[zone["id"]]["on"] = zone["on"]
    elif "/live/zones/" in path:
        zones[path.rpartition("/")[2]].update(data)
    elif path.endswith("/action"):
        clouds.live["led_brightness"] = data["value"]
    elif path.endswith("/user-away"):
        clouds.config = fx.sleep_configuration(is_away=data["is_away"])
    elif "schedules" in data:
        clouds.app_today |= data["schedules"][0]
    else:
        clouds.app_today["bedtime_is_active"] = data["enabled"]


def writes(clouds) -> list:
    return [c[2] for c in clouds.app_calls() if c[0].upper() != "GET"]


def both(on: bool) -> dict:
    return {"zones": [{"id": zone, "on": on} for zone in ("zone_a", "zone_b")]}


async def run(hass, *sequence) -> None:
    script = Script(hass, cv.SCRIPT_SCHEMA(list(sequence)), "invented", "test")
    await script.async_run(context=Context())


def action(name, entity, **data) -> dict:
    return {"action": name, "target": {"entity_id": entity}, "data": data}


async def test_scene_right_after_a_command_is_not_skipped(hass, bed):
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "scene", {})
    await run(
        hass,
        action("switch.turn_off", POWER),
        {"action": "scene.apply", "data": {"entities": {POWER: "on"}}},
    )
    assert writes(bed) == [both(False), both(True)]
    assert hass.states.get(POWER).state == "on"


async def test_condition_right_after_a_command_sees_its_effect(hass, bed):
    await run(
        hass,
        action("switch.turn_off", POWER),
        {"condition": "state", "entity_id": POWER, "state": "off"},
        action("switch.turn_on", AWAY),
        {"condition": "state", "entity_id": AWAY, "state": "on"},
        action("switch.turn_off", SCHEDULE),
    )
    assert writes(bed) == [
        both(False),
        {"user_id": fx.APP_OWNER_ID, "is_away": True},
        {"enabled": False},
    ]


async def test_steps_relative_to_the_current_temperature_add_up(hass, bed):
    warmer = action(
        "climate.set_temperature",
        CLIMATE_A,
        temperature="{{ state_attr('%s', 'temperature') + 1 }}" % CLIMATE_A,
    )
    start = hass.states.get(CLIMATE_A).attributes["temperature"]
    await run(hass, warmer, warmer, warmer)
    assert [w["temp"] for w in writes(bed)] == [start + 1, start + 2, start + 3]


@pytest.mark.parametrize("together", [False, True])
@pytest.mark.parametrize(
    ("entity", "sent"),
    [(POWER, [both(False), both(True)]), (CLIMATE_A, [{"on": False}, {"on": True}])],
)
async def test_two_quick_toggles(hass, bed, entity, sent, together):
    """The second may also come while the first is still waiting."""
    toggle = (entity.partition(".")[0], "toggle", {"entity_id": entity})
    first = hass.async_create_task(hass.services.async_call(*toggle, blocking=True))
    if together:
        while not writes(bed):
            await asyncio.sleep(0)
        assert not first.done()
    else:
        await first
    await hass.services.async_call(*toggle, blocking=True)
    await first
    assert writes(bed) == sent


@pytest.mark.parametrize(("service", "entity", "data", "result"), COMMANDS)
async def test_new_state_is_published_when_the_call_returns(
    hass, bed, service, entity, data, result
):
    started = time.monotonic()
    for _ in range(2):  # the second one within the cooldown of the first
        await hass.services.async_call(
            *service.split("."), {"entity_id": entity, **data}, blocking=True
        )
        assert hass.states.get(entity).state == result
    assert time.monotonic() - started < 1.5
    if entity == AWAY:  # affects the bed too, so that is read as well
        assert hass.states.get(POWER).state == "on"


@pytest.mark.parametrize(("service", "entity", "data", "result"), COMMANDS)
async def test_hanging_api_delays_a_command_up_to_the_limit(
    hass, bed, monkeypatch, service, entity, data, result
):
    monkeypatch.setattr(official_reader, "PUBLISH_GRACE", 0.3)
    bed.gate = asyncio.Event()
    bed.app_hang.add("/v1/sleep-schedules")
    hang = 2 if entity in (SCHEDULE, PHASE_1) else 0  # the mock delays writes too
    started = time.monotonic()
    await hass.services.async_call(
        *service.split("."), {"entity_id": entity, **data}, blocking=True
    )
    assert 0.25 < time.monotonic() - started - hang < 0.8
    assert hass.states.get(entity).state == "unknown"


async def test_away_does_not_wait_for_the_slow_parts(hass, bed):
    """A slow app login, schedule or bed list is no reason not to know."""
    bed.app_hang |= {"/v1/auth/me", "/v1/sleep-schedules"}
    bed.slow = {"/v1/devices": 2.0}
    started = time.monotonic()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": AWAY}, blocking=True
    )
    assert time.monotonic() - started < 1
    assert hass.states.get(AWAY).state == "on"
