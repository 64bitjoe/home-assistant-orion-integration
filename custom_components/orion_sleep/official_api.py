"""Read-only async client for Orion's official API (api.orionsleep.com).

Separate from ``api.py``, which speaks the reverse-engineered app API. Error
messages and logs here never contain the key, a response body or a device id.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any
from urllib.parse import quote

import aiohttp

OFFICIAL_API_BASE_URL = "https://api.orionsleep.com"

# The API serves at most 31 days with sessions in one answer.
MAX_INSIGHT_DAYS = 31

LIVE_TIMEOUT = aiohttp.ClientTimeout(total=10)
READ_TIMEOUT = aiohttp.ClientTimeout(total=30)

DEFAULT_RETRY_AFTER = 60.0
MAX_RETRY_AFTER = 3600.0

_KEY = re.compile(r"os_[\x21-\x7e]+")


class OfficialApiError(Exception):
    """The official API could not answer."""


class OfficialInvalidRequestError(OfficialApiError):
    """400: the API refused the request itself."""


class OfficialAuthError(OfficialApiError):
    """401: the key is unknown, revoked or expired."""


class OfficialForbiddenError(OfficialApiError):
    """403: the key is valid but may not read this."""


class OfficialUnavailableError(OfficialApiError):
    """5xx: out of service, or (503) the API is not open to this account."""


class OfficialConnectionError(OfficialApiError):
    """Network failure or timeout."""


class OfficialRateLimitError(OfficialApiError):
    """429, or a request held back because an earlier 429 still applies."""

    def __init__(self, retry_after: float) -> None:
        super().__init__("rate limited")
        self.retry_after = retry_after


def looks_like_key(value: str) -> bool:
    """True if ``value`` has the form of a personal key."""
    return _KEY.fullmatch(value) is not None


def parse_retry_after(value: str | None) -> float:
    """Seconds to wait, from a ``Retry-After`` number or HTTP date."""
    seconds: float | None = None
    if value:
        try:
            seconds = float(int(value))
        except ValueError:
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                seconds = (when - datetime.now(timezone.utc)).total_seconds()
            except ValueError:
                pass
    if seconds is None or seconds < 0:
        return DEFAULT_RETRY_AFTER
    return min(seconds, MAX_RETRY_AFTER)


class OfficialApiClient:
    """Reads one account through its personal key."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        base_url: str = OFFICIAL_API_BASE_URL,
    ) -> None:
        self._session = session
        self._api_key = api_key
        self._base_url = base_url
        # The limit is per account, so one 429 holds back every request.
        self._blocked_until = 0.0

    async def get_devices(self) -> dict:
        """GET /v1/devices"""
        return await self._get("/v1/devices", "devices")

    async def get_live(self, device_id: str) -> dict:
        """GET /v1/devices/{device_id} (the UUID, not the serial number)"""
        path = f"/v1/devices/{quote(device_id, safe='')}"
        return await self._get(path, "live state", timeout=LIVE_TIMEOUT)

    async def get_sleep_configuration(self) -> dict:
        """GET /v1/sleep-configuration"""
        return await self._get("/v1/sleep-configuration", "sleep configuration")

    async def get_schedules(self) -> dict:
        """GET /v1/schedules"""
        return await self._get("/v1/schedules", "schedules")

    async def get_insights(self, count: int, anchor: str | None = None) -> dict:
        """GET /v1/insights, by day, with every day's sessions"""
        query = (
            f"granularity=day&count={min(count, MAX_INSIGHT_DAYS)}"
            "&include_all_sessions=true"
        )
        if anchor:
            query += f"&anchor={quote(anchor, safe='')}"
        return await self._get(f"/v1/insights?{query}", "insights")

    async def _get(
        self, path: str, what: str, timeout: aiohttp.ClientTimeout | None = None
    ) -> dict:
        """Send one GET; ``what`` is the only description used in errors."""
        wait = self._blocked_until - monotonic()
        if wait > 0:
            raise OfficialRateLimitError(wait)
        try:
            async with self._session.get(
                f"{self._base_url}{path}",
                headers={"Authorization": f"Bearer {self._api_key}"},
                # A followed redirect could hand the key to another address.
                allow_redirects=False,
                timeout=timeout or READ_TIMEOUT,
            ) as resp:
                status = resp.status
                retry_after = resp.headers.get("Retry-After")
                body = await resp.read() if status == 200 else b""
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            # "from None": aiohttp errors can carry the request headers.
            raise OfficialConnectionError(
                f"{what}: {type(err).__name__}"
            ) from None

        if status != 200:
            self._raise_for_status(status, what, retry_after)
        try:
            data: Any = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise OfficialApiError(f"{what}: unexpected answer")
        return data

    def _raise_for_status(
        self, status: int, what: str, retry_after: str | None
    ) -> None:
        if status == 429:
            seconds = parse_retry_after(retry_after)
            self._blocked_until = monotonic() + seconds
            raise OfficialRateLimitError(seconds)
        error: type[OfficialApiError] = {
            400: OfficialInvalidRequestError,
            401: OfficialAuthError,
            403: OfficialForbiddenError,
        }.get(
            status, OfficialUnavailableError if status >= 500 else OfficialApiError
        )
        raise error(f"{what}: HTTP {status}")
