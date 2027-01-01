"""Without an official key: behaviour with missing readings, as at e53404d.

These tests also pass on the code of that commit.
"""

from __future__ import annotations

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from tests import official_fixtures as fx

from .conftest import make_entry, setup

CLIMATE_A = "climate.side_a_bed_climate_zone_a"
POWER = "switch.invented_bed_power"
AWAY = "switch.invented_bed_away_mode"
SCHEDULE = "switch.invented_bed_sleep_schedule"
LED = "number.invented_bed_led_brightness"
PHASE_1 = "number.invented_bed_asleep_phase_1_offset"
CONTROLS = (CLIMATE_A, POWER, AWAY, SCHEDULE, LED, PHASE_1)
LIVE_URL = f"app:/v1/devices/{fx.SERIAL}/live"


def state(hass, entity) -> str:
    return hass.states.get(entity).state


async def toggle(hass, entity) -> None:
    await hass.services.async_call(
        entity.partition(".")[0], "toggle", {"entity_id": entity}, blocking=True
    )


def writes(clouds) -> list:
    return [c[1:] for c in clouds.app_calls() if c[0].upper() != "GET"]


async def test_missing_live_state(hass, clouds):
    """A climate zone without a reading counts as off; the others are unknown."""
    clouds.app_live = {}
    await setup(hass, make_entry(hass))
    assert state(hass, CLIMATE_A) == "off"
    assert hass.states.get(CLIMATE_A).attributes["hvac_action"] == "off"
    assert state(hass, POWER) == "unknown"
    assert state(hass, LED) == "unknown"


@pytest.mark.parametrize(
    ("entity", "written"),
    [
        (
            POWER,
            (
                LIVE_URL,
                {"zones": [{"id": "zone_a", "on": True}, {"id": "zone_b", "on": True}]},
            ),
        ),
        (CLIMATE_A, (f"{LIVE_URL}/zones/zone_a", {"on": True})),
    ],
)
async def test_toggle_of_an_unknown_state_turns_on(hass, clouds, entity, written):
    clouds.app_live = {}
    await setup(hass, make_entry(hass))
    clouds.calls.clear()
    await toggle(hass, entity)
    assert writes(clouds) == [written]


async def test_schedule_without_the_active_field_is_off(hass, clouds):
    del clouds.app_today["bedtime_is_active"]
    await setup(hass, make_entry(hass))
    assert state(hass, SCHEDULE) == "off"


async def test_missing_schedule_is_unknown(hass, clouds):
    clouds.app_today = {}
    await setup(hass, make_entry(hass))
    assert state(hass, SCHEDULE) == "unknown"
    assert state(hass, PHASE_1) == "unknown"


async def test_controls_are_unavailable_after_a_failed_refresh(
    hass, clouds, monkeypatch
):
    entry = make_entry(hass)
    await setup(hass, entry)
    coordinator = entry.runtime_data
    assert "unavailable" not in {state(hass, e) for e in CONTROLS}

    async def fail():
        raise UpdateFailed("invented")

    with monkeypatch.context() as patched:
        patched.setattr(coordinator, "_async_update_data", fail)
        await coordinator.async_refresh()
    assert {state(hass, e) for e in CONTROLS} == {"unavailable"}
    await coordinator.async_refresh()
    assert "unavailable" not in {state(hass, e) for e in CONTROLS}


async def test_power_without_zones_does_nothing(hass, clouds):
    entry = make_entry(hass)
    await setup(hass, entry)
    entry.runtime_data.devices[0]["zones"] = []
    clouds.calls.clear()
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": POWER}, blocking=True
    )
    assert writes(clouds) == []


@pytest.mark.parametrize(("is_on", "sent"), [(True, {}), (False, {"on": True})])
async def test_set_temperature_turns_on_only_a_zone_that_is_off(
    hass, clouds, is_on, sent
):
    clouds.app_live["zones"][0]["on"] = is_on
    await setup(hass, make_entry(hass))
    clouds.calls.clear()
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": CLIMATE_A, "temperature": 30.5},
        blocking=True,
    )
    assert writes(clouds) == [(f"{LIVE_URL}/zones/zone_a", {**sent, "temp": 30.5})]
