"""The official API client against a real local HTTP server."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.orion_sleep import official_api as api

KEY = "os_secret_key_value"


@pytest.fixture
async def server(socket_enabled):
    """A server whose answer each test sets; it records what it received."""
    seen: list[web.Request] = []
    state = {"handler": None}

    async def handle(request):
        seen.append(request)
        return await state["handler"](request)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    test_server = TestServer(app)
    await test_server.start_server()
    async with aiohttp.ClientSession() as session:
        client = api.OfficialApiClient(
            session, KEY, base_url=str(test_server.make_url("")).rstrip("/")
        )
        yield client, state, seen
    await test_server.close()


def answer(status=200, body=None, headers=None, text=None):
    async def handler(_request):
        if text is not None:
            return web.Response(status=status, text=text, headers=headers)
        return web.json_response(body or {}, status=status, headers=headers)

    return handler


async def test_reads_use_documented_paths_and_bearer_key(server):
    client, state, seen = server
    state["handler"] = answer(body={"ok": 1})
    assert await client.get_devices() == {"ok": 1}
    await client.get_live("id/with slash")
    await client.get_sleep_configuration()
    await client.get_schedules()
    await client.get_insights(8)
    await client.get_insights(99, "2026-12-04")
    assert {r.method for r in seen} == {"GET"}
    assert {r.headers["Authorization"] for r in seen} == {f"Bearer {KEY}"}
    assert [r.raw_path for r in seen] == [
        "/v1/devices",
        "/v1/devices/id%2Fwith%20slash",
        "/v1/sleep-configuration",
        "/v1/schedules",
        "/v1/insights?granularity=day&count=8&include_all_sessions=true",
        "/v1/insights?granularity=day&count=31&include_all_sessions=true"
        "&anchor=2026-12-04",
    ]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, api.OfficialInvalidRequestError),
        (401, api.OfficialAuthError),
        (403, api.OfficialForbiddenError),
        (404, api.OfficialApiError),
        (429, api.OfficialRateLimitError),
        (500, api.OfficialUnavailableError),
        (503, api.OfficialUnavailableError),
    ],
)
async def test_statuses(server, status, error):
    client, state, _ = server
    state["handler"] = answer(status, {"error": {"code": "x", "message": "m"}})
    with pytest.raises(error):
        await client.get_devices()


async def test_redirects_are_refused_and_never_followed(server):
    client, state, seen = server

    async def handler(request):
        if request.path == "/stolen":
            return web.json_response({"devices": []})
        raise web.HTTPFound("/stolen")

    state["handler"] = handler
    with pytest.raises(api.OfficialApiError):
        await client.get_devices()
    assert [r.path for r in seen] == ["/v1/devices"]


async def test_slow_server_becomes_a_connection_error(server, monkeypatch):
    client, state, _ = server
    monkeypatch.setattr(api, "LIVE_TIMEOUT", aiohttp.ClientTimeout(total=0.05))

    async def handler(_request):
        await asyncio.sleep(1)
        return web.json_response({})

    state["handler"] = handler
    with pytest.raises(api.OfficialConnectionError):
        await client.get_live("x")


async def test_refused_connection_becomes_a_connection_error(socket_enabled):
    async with aiohttp.ClientSession() as session:
        client = api.OfficialApiClient(session, KEY, base_url="http://127.0.0.1:1")
        with pytest.raises(api.OfficialConnectionError):
            await client.get_devices()


@pytest.mark.parametrize("text", ["<html>", "[1]", ""])
async def test_answers_that_are_not_json_objects(server, text):
    client, state, _ = server
    state["handler"] = answer(text=text)
    with pytest.raises(api.OfficialApiError):
        await client.get_devices()


async def test_rate_limit_stops_all_requests_until_it_ends(server, monkeypatch):
    client, state, seen = server
    now = [1000.0]
    monkeypatch.setattr(api, "monotonic", lambda: now[0])
    state["handler"] = answer(429, headers={"Retry-After": "90"})
    with pytest.raises(api.OfficialRateLimitError) as err:
        await client.get_devices()
    assert err.value.retry_after == 90

    state["handler"] = answer(body={"ok": 1})
    now[0] += 89
    with pytest.raises(api.OfficialRateLimitError) as err:
        await client.get_schedules()
    assert err.value.retry_after == pytest.approx(1)
    assert len(seen) == 1

    now[0] += 2
    assert await client.get_schedules() == {"ok": 1}


def test_retry_after_values():
    assert api.parse_retry_after("12") == 12
    assert api.parse_retry_after(None) == 60
    assert api.parse_retry_after("soon") == 60
    assert api.parse_retry_after("-5") == 60
    assert api.parse_retry_after("999999999") == 3600
    later = datetime.now(timezone.utc) + timedelta(seconds=120)
    assert 110 < api.parse_retry_after(format_datetime(later, usegmt=True)) <= 120


async def test_nothing_secret_in_errors_or_logs(server, caplog):
    client, state, _ = server
    caplog.set_level(logging.DEBUG)
    for status in (400, 401, 403, 404, 429, 500, 200):
        client._blocked_until = 0
        state["handler"] = answer(status, text="body-with-private-data")
        with pytest.raises(api.OfficialApiError) as err:
            await client.get_live("private-device-id")
        text = f"{err.value!r} {err.value} {err.value.__cause__!r}"
        for secret in (KEY, "private"):
            assert secret not in text
    assert KEY not in repr(client)
    own = [r.getMessage() for r in caplog.records if "orion" in r.name]
    assert not any(KEY in m or "private" in m for m in own)


@pytest.mark.parametrize(
    ("key", "ok"),
    [
        ("os_abcDEF123", True),
        ("os_", False),
        ("sk_abc", False),
        ("os_a b", False),
        ("os_a\r\nX-Evil: 1", False),
        ("os_ключ", False),
        ("", False),
    ],
)
def test_key_format(key, ok):
    assert api.looks_like_key(key) is ok
