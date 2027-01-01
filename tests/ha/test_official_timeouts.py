"""An app API that does not answer must not hold up official mode.

Apart from the other tests because these need a running clock: a frozen one
also stops asyncio's timers.
"""

from __future__ import annotations

import time

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.orion_sleep import official_reader

from .conftest import KEY, make_entry, setup

CLIMATE_A = "climate.side_a_bed_climate_zone_a"
HR_A = "sensor.side_a_heart_rate_zone_a"
PHASE_1 = "number.invented_bed_asleep_phase_1_offset"


@pytest.fixture(autouse=True)
def _short_timeout(monkeypatch):
    monkeypatch.setattr(official_reader, "APP_TIMEOUT", 0.05, raising=False)


@pytest.mark.parametrize("path", ["/v1/auth/me", "/v1/sleep-schedules", "/v2/insights"])
async def test_hanging_app_api_does_not_hold_up_readings(hass, clouds, path):
    clouds.app_hang.add(path)
    partner = {"access_token": "a", "refresh_token": "r", "expires_at": 9e12}
    entry = make_entry(hass, official_api_key=KEY, partner=partner)
    started = time.monotonic()
    await setup(hass, entry)
    assert time.monotonic() - started < 1.5
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(CLIMATE_A).state == "heat_cool"
    assert hass.states.get(HR_A).state == "55"
    expected = "-2" if path == "/v2/insights" else "unknown"
    assert hass.states.get(PHASE_1).state == expected


async def test_hanging_app_bed_list_is_given_up(hass, clouds):
    clouds.app_hang.add("/v1/devices")
    clouds.fail["/v1"] = (503, {})
    entry = make_entry(hass, official_api_key=KEY)
    started = time.monotonic()
    await setup(hass, entry)
    assert time.monotonic() - started < 1.5
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_without_key_a_slow_answer_is_still_awaited(hass, clouds):
    clouds.app_hang.add("/v1/sleep-schedules")
    entry = make_entry(hass)
    await setup(hass, entry)
    assert hass.states.get(PHASE_1).state == "-2"
