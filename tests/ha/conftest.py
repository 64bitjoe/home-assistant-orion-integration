"""A fake pair of Orion clouds (app API + official API) for Home Assistant tests."""

from __future__ import annotations

import asyncio
import re
import time
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse as _BaseResponse,
)

# Imported before Home Assistant puts its own test "custom_components" on the path.
import custom_components.orion_sleep  # noqa: F401
from tests import official_fixtures as fx

DOMAIN = "orion_sleep"
KEY = "os_test_owner_key"
PARTNER_KEY = "os_test_partner_key"
APP = "https://api1.orionbed.com"
OFFICIAL = "https://api.orionsleep.com"


class AiohttpClientMockResponse(_BaseResponse):
    """The stock mock, plus the attributes the app client reads."""

    content_length = None
    reason = "mocked"

    @property
    def ok(self) -> bool:
        return self.status < 400


def app_session(zone: str, asleep: int) -> dict:
    return {
        "session_id": "app",
        "zone_id": zone,
        "is_in_progress": False,
        "sleep_summary": {"time_asleep": asleep},
        "heart_rate": {"average": 61, "min": 50, "max": 80},
        "temperature": {"values": [24.0, 26.0]},
    }


class FakeClouds:
    """Answers both APIs; tests change the attributes and read ``calls``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []
        self.queries: list[dict] = []
        self.fail: dict[str, tuple[int, dict]] = {}  # path prefix -> status, headers
        self.app_fail: dict[str, int] = {}
        self.app_read_fail = False  # reads fail, commands are accepted
        self.raise_for: dict[str, Exception] = {}
        self.app_hang: set[str] = set()  # paths that answer after 2 s
        self.gate: asyncio.Event | None = None  # holds official answers back
        self.delay = 0.0  # seconds before official answers; not with a frozen clock
        self.slow: dict[str, float] = {}  # the same for one path
        self.app_user_id = fx.APP_OWNER_ID
        self.app_today = {
            "day": 4,
            "bedtime": "22:15",
            "wakeup": "06:15",
            "bedtime_is_active": True,
            "bedtime_temp": 26.0,
            "phase_1_temp": 24.5,
            "phase_2_temp": 23.0,
            "wakeup_temp": 29.0,
        }
        self.key_user = {KEY: fx.OWNER_ID, PARTNER_KEY: fx.PARTNER_ID}
        self.bad_keys: set[str] = set()
        self.live = fx.live()
        self.devices = {
            KEY: fx.devices(fx.OWNER_ID),
            PARTNER_KEY: fx.devices(fx.PARTNER_ID),
        }
        self.insights = {
            KEY: fx.insights("zone_a"),
            PARTNER_KEY: fx.insights("zone_b", fx.PARTNER_ID, hr=66),
        }
        self.config = fx.sleep_configuration()
        self.schedules = fx.schedules()
        self.app_live = {
            **fx.live(),
            "led_brightness": 77,
        }

    def official_calls(self, path: str | None = None) -> list:
        return [
            c
            for c in self.calls
            if c[1].startswith("official:")
            and (path is None or c[1] == f"official:{path}")
        ]

    def app_calls(self, method: str | None = None) -> list:
        return [
            c
            for c in self.calls
            if c[1].startswith("app:") and (method is None or c[0] == method)
        ]

    async def app(self, method, url, data):
        path = url.path
        self.calls.append((method, f"app:{path}", None))
        if path in self.app_hang:
            await asyncio.sleep(2)
        for prefix, status in self.app_fail.items():
            if path.startswith(prefix):
                return AiohttpClientMockResponse(method, url, status=status, text="no")
        if self.app_read_fail and method.upper() == "GET":
            return AiohttpClientMockResponse(method, url, status=500, text="no")
        if path == "/v1/auth/me":
            body = {
                "response": {"id": self.app_user_id, "email": "invented@example.com"}
            }
        elif path == "/v1/devices":
            body = {"response": fx.devices()}
        elif path.endswith("/live") and method.upper() == "GET":
            body = {"response": self.app_live}
        elif path == "/v1/sleep-schedules" and method.upper() == "GET":
            body = {
                "response": {
                    "schedules": {self.app_user_id: [self.app_today]},
                    "today_sleep_schedule": {self.app_user_id: self.app_today},
                }
            }
        elif path == "/v2/insights":
            body = {
                "data": {"2026-12-03": {"sessions": [app_session("zone_a", 100)]}},
                "overview": {"2026-12-03": {"score": 50}},
            }
        else:
            self.calls[-1] = (method, f"app:{path}", data)
            body = {"success": True}
        return AiohttpClientMockResponse(method, url, json=body)

    async def official(self, method, url, data):
        path = url.path
        # The mocker hands headers only to mock_calls, so tests find the key there.
        key = self._key_from_last_call()
        self.calls.append((method, f"official:{path}", key))
        self.queries.append(dict(url.query))
        if seconds := self.slow.get(path, self.delay):
            await asyncio.sleep(seconds)
        if self.gate is not None:
            await self.gate.wait()
        for prefix, err in self.raise_for.items():
            if path.startswith(prefix):
                raise err
        if key in self.bad_keys or key not in self.key_user:
            return AiohttpClientMockResponse(
                method,
                url,
                status=401,
                json={"error": {"code": "unauthorized", "message": "secret-ish"}},
            )
        for prefix, (status, headers) in self.fail.items():
            if path.startswith(prefix):
                return AiohttpClientMockResponse(
                    method,
                    url,
                    status=status,
                    headers=headers,
                    json={"error": {"code": "failed", "message": "secret-ish"}},
                )
        if path == "/v1/devices":
            body = self.devices[key]
        elif path == f"/v1/devices/{fx.DEVICE_ID}":
            body = self.live
        elif path == "/v1/sleep-configuration":
            body = self.config
        elif path == "/v1/schedules":
            body = self.schedules
        elif path == "/v1/insights":
            body = self.insights[key]
        else:
            return AiohttpClientMockResponse(method, url, status=404, json={})
        return AiohttpClientMockResponse(method, url, json=body)

    def _key_from_last_call(self) -> str | None:
        headers = self.mocker.mock_calls[-1][3] or {}
        return headers.get("Authorization", "").removeprefix("Bearer ")


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    return


@pytest.fixture
def ws_sync():
    """Stop real sockets, and record whether the WebSocket was asked to start."""
    with patch(
        "custom_components.orion_sleep.websocket.OrionWebSocketManager.sync_to_serials"
    ) as mock:
        yield mock


@pytest.fixture
def clouds(aioclient_mock, ws_sync) -> FakeClouds:
    fake = FakeClouds()
    fake.mocker = aioclient_mock
    for method in ("get", "put", "post"):
        aioclient_mock.request(
            method, re.compile(f"^{re.escape(APP)}/"), side_effect=fake.app
        )
        aioclient_mock.request(
            method, re.compile(f"^{re.escape(OFFICIAL)}/"), side_effect=fake.official
        )
    return fake


def make_entry(hass, **extra) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Orion Sleep (invented@example.com)",
        unique_id="invented@example.com",
        data={
            "auth_method": "email",
            "auth_value": "invented@example.com",
            "access_token": "app-access",
            "refresh_token": "app-refresh",
            "expires_at": time.time() + 10 * 365 * 86400,
            **extra,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def setup(hass, entry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
