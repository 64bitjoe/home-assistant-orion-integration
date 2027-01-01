"""Feeds the coordinator from the official Orion API.

Created only when the config entry holds an official API key. Two independent
rhythms:

* live state every ``LIVE_INTERVAL``. A live read only tells entities to
  re-read; it never calls ``async_set_updated_data``, which would restart the
  coordinator's own timer and so postpone the slower refresh for ever.
* everything else on the coordinator's normal refresh (the user's polling
  interval), sooner after a temporary failure.

Control stays on the app API, so the app login is kept alive here as well.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from . import official_normalize as normalize
from . import util
from .api import OrionApiError, OrionAuthError
from .const import (
    CONF_INSIGHTS_DAYS,
    CONF_SCAN_INTERVAL,
    DEFAULT_INSIGHTS_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .official_api import (
    OfficialApiClient,
    OfficialApiError,
    OfficialAuthError,
    OfficialForbiddenError,
    OfficialInvalidRequestError,
    OfficialRateLimitError,
)
from .websocket import OrionWsState

if TYPE_CHECKING:
    from .coordinator import OrionDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

LIVE_INTERVAL = timedelta(seconds=15)
# Live values older than this are shown as unavailable while reads fail.
LIVE_MAX_AGE = 120.0
# Two quick commands share one extra read; each burst also gets a second read
# this long afterwards, in case the first came before the bed had reacted.
CONTROL_COOLDOWN = 3.0
# First retry after a temporary failure; doubles up to the polling interval.
RETRY_DELAY = 60.0

# What the official API calls "today" when no anchor is given.
API_TIME_ZONE = "America/Los_Angeles"


class OfficialReader:
    """Reads the official API on behalf of one coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: OrionDataUpdateCoordinator,
        api_key: str,
        partner_key: str | None,
    ) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._entry = coordinator.config_entry
        session = async_get_clientsession(hass)
        self._client = OfficialApiClient(session, api_key)
        self.partner_client = (
            OfficialApiClient(session, partner_key) if partner_key else None
        )

        # The account the key belongs to; schedules are looked up by it.
        self.user_id: str | None = None
        self.is_away: bool | None = None
        self.auth_failed = False

        # Per source ("insights", "live:<device id>", ...), monotonic times.
        self._read_at: dict[str, float] = {}
        self._failing_since: dict[str, float] = {}

        # Set while a slow refresh runs into something worth retrying soon.
        self._retry_wanted = False
        self._retry_after = 0.0
        self._retries = 0

        self._live_lock = asyncio.Lock()
        self._unsub_live: Callable[[], None] | None = None
        self._after_control: Debouncer = Debouncer(
            hass,
            _LOGGER,
            cooldown=CONTROL_COOLDOWN,
            immediate=True,
            function=self.async_poll_live,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────

    @callback
    def async_start(self) -> None:
        """Start live polling. Call once the entry is set up."""
        if self._unsub_live is None and not self._entry.pref_disable_polling:
            self._unsub_live = async_track_time_interval(
                self._hass, self._on_live_tick, LIVE_INTERVAL, cancel_on_shutdown=True
            )

    @callback
    def async_stop(self) -> None:
        """Stop polling and withdraw this entry's repair issues."""
        if self._unsub_live is not None:
            self._unsub_live()
            self._unsub_live = None
        self._after_control.async_shutdown()
        self._set_issue("official_key_invalid", False)
        self._set_issue("official_partner_key_invalid", False)

    # ── Live state ────────────────────────────────────────────────────

    @callback
    def _on_live_tick(self, _now: datetime) -> None:
        # A refused key is tried again by the slow refresh, not every 15 s.
        if self.auth_failed or self._live_lock.locked():
            return
        self._entry.async_create_background_task(
            self._hass, self.async_poll_live(), "orion_sleep official live state"
        )

    async def async_poll_live(self) -> None:
        """Read the live state of every bed now and update the entities."""
        if self.auth_failed:
            return
        try:
            await self._read_live()
        except OfficialAuthError:
            self._set_auth_failed(True)
        self._coordinator.async_update_listeners()

    async def async_after_control(self) -> None:
        """Show the effect of a command: read now, and once more shortly after."""
        await self._after_control.async_call()
        await self._after_control.async_call()

    async def _read_live(self) -> None:
        coordinator = self._coordinator
        async with self._live_lock:
            for device_id in self._device_ids():
                live = await self._read(
                    f"live:{device_id}",
                    self._client.get_live(device_id),
                    normalize.normalize_live,
                )
                if live is not None:
                    coordinator.live_devices[device_id] = live

    def _device_ids(self) -> list[str]:
        return [d["id"] for d in self._coordinator.devices if d.get("id")]

    # ── Slow refresh ──────────────────────────────────────────────────

    async def async_refresh(self) -> dict:
        """Read everything; a failed part keeps its previous value."""
        previous = self._coordinator.data or {}
        data = {
            key: previous.get(key) or {}
            for key in ("schedules", "insights", "insights_partner")
        }
        self._retry_wanted = False
        self._retry_after = 0.0

        await self._keep_app_login()
        try:
            await self._read_owner(data)
        except OfficialAuthError:
            self._set_auth_failed(True)
        else:
            if "devices" not in self._failing_since:
                self._set_auth_failed(False)
        if not self._coordinator.devices:
            await self._devices_from_app()
        await self._read_partner(data)
        self._plan_next_refresh()
        return data

    async def _read_owner(self, data: dict) -> None:
        coordinator = self._coordinator
        client = self._client

        payload = await self._read(
            "devices",
            client.get_devices(),
            lambda raw: (normalize.normalize_devices(raw), normalize.account_id(raw)),
        )
        if payload is not None:
            devices, self.user_id = payload
            coordinator.devices = util.dedupe_devices_by_id(devices)
            known = set(self._device_ids())
            coordinator.live_devices = {
                k: v for k, v in coordinator.live_devices.items() if k in known
            }

        await self._read_live()

        away = await self._read(
            "away",
            client.get_sleep_configuration(),
            lambda raw: (normalize.normalize_away(raw),),
        )
        if away is not None:
            (self.is_away,) = away

        schedules = await self._read(
            "schedules", client.get_schedules(), normalize.normalize_schedules
        )
        if schedules is not None:
            data["schedules"] = schedules

        insights = await self._read(
            "insights", self._get_insights(client), self._parse_insights
        )
        if insights is not None:
            data["insights"] = insights

    async def _read_partner(self, data: dict) -> None:
        """The other side's nights: official partner key, else linked app account."""
        if self.partner_client is None:
            try:
                await self._coordinator.async_read_partner_insights(data)
            except TimeoutError:
                _LOGGER.warning("Failed to fetch partner insights: timeout")
            return
        try:
            insights = await self._read(
                "partner insights",
                self._get_insights(self.partner_client),
                self._parse_insights,
            )
        except OfficialAuthError:
            data["insights_partner"] = {}
            self._set_issue("official_partner_key_invalid", True)
            return
        if insights is not None:
            data["insights_partner"] = insights
            self._set_issue("official_partner_key_invalid", False)

    async def _get_insights(self, client: OfficialApiClient) -> dict:
        days = self._entry.options.get(CONF_INSIGHTS_DAYS, DEFAULT_INSIGHTS_DAYS)
        # The app API is asked for today and the N days before it.
        count = days + 1
        anchor = await self._insights_anchor()
        if anchor is not None:
            try:
                return await client.get_insights(count, anchor)
            except OfficialInvalidRequestError:
                _LOGGER.debug("Official API refused the insights date; using its own")
        return await client.get_insights(count)

    async def _insights_anchor(self) -> str | None:
        name = next(
            (d["timezone"] for d in self._coordinator.devices if d.get("timezone")), None
        )
        bed_zone = await dt_util.async_get_time_zone(name) if name else None
        api_zone = await dt_util.async_get_time_zone(API_TIME_ZONE)
        return normalize.insights_anchor(
            dt_util.now(bed_zone).date(), dt_util.now(api_zone).date()
        )

    def _parse_insights(self, raw: Any) -> dict:
        return normalize.normalize_insights(raw, set(self._device_ids()))

    def _plan_next_refresh(self) -> None:
        """Normal interval, or earlier while something is temporarily failing."""
        delay = float(self._scan_interval)
        if self._retry_wanted:
            delay = min(delay, RETRY_DELAY * 2**self._retries)
            delay = max(delay, self._retry_after)
            self._retries = min(self._retries + 1, 10)
        else:
            self._retries = 0
        self._coordinator.update_interval = timedelta(seconds=delay)

    @property
    def _scan_interval(self) -> int:
        return self._entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

    # ── App login (still used for control) ────────────────────────────

    async def _keep_app_login(self) -> None:
        """Keep the app tokens usable; ask for a new login if they are not."""
        coordinator = self._coordinator
        try:
            if coordinator.user_id:
                await coordinator.api_client.ensure_valid_token()
            else:
                coordinator.user = await coordinator.api_client.get_current_user()
                coordinator.user_id = coordinator.user.get("id", "")
        except OrionAuthError:
            # Readings do not depend on this login, so do not fail the refresh.
            self._entry.async_start_reauth(self._hass)
        except (OrionApiError, TimeoutError) as err:
            _LOGGER.debug("Orion app login check failed: %s", type(err).__name__)

    async def _devices_from_app(self) -> None:
        """Bed list for creating entities while the official API gives none.

        Without it a refused key would stop the whole setup, including the
        options menu in which the key can be replaced or removed.
        """
        try:
            devices = await self._coordinator.api_client.list_devices()
        except (OrionApiError, TimeoutError) as err:
            raise UpdateFailed(
                f"No bed list from either Orion API ({type(err).__name__})"
            ) from err
        self._coordinator.devices = util.dedupe_devices_by_id(devices)

    # ── Results and problems ──────────────────────────────────────────

    async def _read(
        self, source: str, request: Awaitable[dict], parse: Callable[[Any], _T]
    ) -> _T | None:
        """Run one read. None means it failed; only a refused key is raised."""
        try:
            result = parse(await request)
        except OfficialAuthError:
            self._failing_since.setdefault(source, monotonic())
            raise
        except (OfficialApiError, normalize.UnexpectedShape) as err:
            if source not in self._failing_since:
                _LOGGER.warning(
                    "Official Orion API: reading %s failed (%s)",
                    source.partition(":")[0],
                    type(err).__name__,
                )
            self._failing_since.setdefault(source, monotonic())
            # Live state has its own timer, and a 403 will not fix itself.
            if not source.startswith("live:") and not isinstance(
                err, OfficialForbiddenError
            ):
                self._retry_wanted = True
                if isinstance(err, OfficialRateLimitError):
                    self._retry_after = max(self._retry_after, err.retry_after)
            return None
        if self._failing_since.pop(source, None) is not None:
            _LOGGER.info(
                "Official Orion API: reading %s works again", source.partition(":")[0]
            )
        self._read_at[source] = monotonic()
        return result

    def _set_auth_failed(self, failed: bool) -> None:
        if failed and not self.auth_failed:
            _LOGGER.error(
                "The official Orion API refused the API key; replace or remove it "
                "in the integration's Configure menu"
            )
        self.auth_failed = failed
        self._set_issue("official_key_invalid", failed)

    def _set_issue(self, key: str, active: bool) -> None:
        issue_id = f"{key}_{self._entry.entry_id}"
        if not active:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=key,
        )

    # ── State for entities ────────────────────────────────────────────

    def is_available(self, source: str, device_id: str) -> bool:
        """Whether values of ``source`` are present and not too old."""
        if self.auth_failed:
            return False
        max_age = 3.0 * self._scan_interval
        if source == "live":
            source, max_age = f"live:{device_id}", LIVE_MAX_AGE
        if source not in self._read_at:
            return False
        return (
            source not in self._failing_since
            or monotonic() - self._read_at[source] <= max_age
        )

    def connection_state(self, device_id: str | None) -> str:
        """Live-read health in the words of the Live Connection sensor."""
        source = f"live:{device_id}"
        if self.auth_failed:
            return OrionWsState.AUTH_FAILED
        if source in self._failing_since:
            return OrionWsState.RECONNECTING
        if source not in self._read_at:
            return OrionWsState.CONNECTING
        live = self._coordinator.live_devices.get(device_id or "") or {}
        if (live.get("status") or {}).get("online") is False:
            return OrionWsState.DEVICE_OFFLINE
        return OrionWsState.CONNECTED

    def last_read_at(self, device_id: str | None) -> float:
        """Monotonic time of the last good live read, or 0."""
        return self._read_at.get(f"live:{device_id}", 0.0)
