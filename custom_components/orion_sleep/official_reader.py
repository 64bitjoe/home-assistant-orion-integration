"""Feeds the coordinator from the official Orion API.

Created only when the config entry holds an official API key. Two independent
rhythms:

* live state every ``LIVE_INTERVAL``. A live read only tells entities to
  re-read; it never calls ``async_set_updated_data``, which would restart the
  coordinator's own timer and so postpone the slower refresh for ever.
* everything else on the coordinator's normal refresh (the user's polling
  interval), sooner after a temporary failure.

Control stays on the app API, so the app login is kept alive here as well, and
the schedule that the schedule controls write to is read from there.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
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
# Live values older than this are no longer shown while reads fail.
LIVE_MAX_AGE = 120.0
# Each command is followed by a read at once, and by a second one this long after
# it, in case the first came before the bed had reacted. Commands given in the
# meantime share that second read. Live state, and everything else.
LIVE_COOLDOWN = 3.0
FULL_COOLDOWN = 10.0
# How long a control may show the state from before a command while the new one
# is being read. After this it shows "unknown" instead.
PUBLISH_GRACE = 5.0
# First retry after a temporary failure; doubles up to the polling interval.
RETRY_DELAY = 60.0
# One 401 can be a hiccup at Orion. A key counts as refused when a retry after
# this long is refused too; from then on it is tried at the slower interval.
KEY_CONFIRM_DELAY = 60.0
KEY_RETRY_INTERVAL = 300.0
# For each step that uses the app API. Commands are not limited by this.
APP_TIMEOUT = 30.0

PARTNER_INSIGHTS = "partner insights"
# Today's schedule as the app API has it.
APP_SCHEDULE = "app schedule"
_APP_SCHEDULE_FIELDS = (
    "day",
    "bedtime_temp",
    "phase_1_temp",
    "phase_2_temp",
    "wakeup_temp",
    "bedtime_is_active",
)
# What an app call can raise, including for answers of an unexpected shape.
_APP_ERRORS = (
    OrionApiError,
    TimeoutError,
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
)

# What the official API calls "today" when no anchor is given.
API_TIME_ZONE = "America/Los_Angeles"


class _ReadsAfterCommand:
    """Runs one kind of read after commands, in the background, one at a time."""

    def __init__(
        self,
        reader: OfficialReader,
        function: Callable[[], Awaitable[None]],
        cooldown: float,
    ) -> None:
        self._reader = reader
        self._function = function
        self._cooldown = cooldown
        self._due = 0
        self._unsub_cooldown: Callable[[], None] | None = None
        self.is_running = False

    @callback
    def async_request(self) -> None:
        # A read that is running now may have begun before the command.
        self._due = 2
        self._async_run_next()

    @callback
    def async_stop(self) -> None:
        self._due = 0
        if self._unsub_cooldown is not None:
            self._unsub_cooldown()
            self._unsub_cooldown = None

    @callback
    def _async_run_next(self, _now: datetime | None = None) -> None:
        if _now is not None:
            self._unsub_cooldown = None
        if not self._due or self.is_running or self._unsub_cooldown is not None:
            return
        self._due -= 1
        self.is_running = True
        self._reader.async_create_task(self._run(), "orion_sleep read after command")

    async def _run(self) -> None:
        commands = self._reader.commands
        try:
            await self._function()
        except Exception:
            _LOGGER.exception("Reading the Orion state after a command failed")
        finally:
            self.is_running = False
        if self._reader.is_stopped:
            return
        self._unsub_cooldown = async_call_later(
            self._reader.hass,
            self._cooldown,
            HassJob(self._async_run_next, cancel_on_shutdown=True),
        )
        self._reader.async_read_after_command_done(commands)


class OfficialReader:
    """Reads the official API on behalf of one coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: OrionDataUpdateCoordinator,
        api_key: str,
        partner_key: str | None,
    ) -> None:
        self.hass = hass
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
        # When the current run of 401 answers began, for each key.
        self._refused_since: float | None = None
        self._partner_refused_since: float | None = None
        # Set while the key rests until its next try.
        self._unsub_key_retry: Callable[[], None] | None = None
        self._stopped = False

        # Per source ("insights", "live:<device id>", ...), monotonic times.
        self._read_at: dict[str, float] = {}
        self._failing_since: dict[str, float] = {}

        # Which readings are older than a command. Counted instead of timed:
        # a read only counts as newer if it began after the app had accepted
        # the command. ``_commanded`` has the last command for each thing that
        # commands change, ``_commands_before`` the count when a read began.
        self.commands = 0
        self._commanded: dict[str, int] = {}
        self._commands_before: dict[str, int] = {}
        self._unsub_grace: Callable[[], None] | None = None

        # Today's schedule in the app API. Not in the coordinator's data, which
        # is only replaced at the end of a refresh.
        self.app_schedule: dict = {}

        # Set while a slow refresh runs into something worth retrying soon.
        self._retry_wanted = False
        self._retry_after = 0.0
        self._retries = 0

        self._live_lock = asyncio.Lock()
        self._unsub_live: Callable[[], None] | None = None
        self._live_after_command = _ReadsAfterCommand(
            self, self.async_poll_live, LIVE_COOLDOWN
        )
        self._full_after_command = _ReadsAfterCommand(
            self, coordinator.async_refresh, FULL_COOLDOWN
        )

    # ── Lifecycle ─────────────────────────────────────────────────────

    @callback
    def async_start(self) -> None:
        """Start live polling. Call once the entry is set up."""
        if self._unsub_live is None and not self._entry.pref_disable_polling:
            self._unsub_live = async_track_time_interval(
                self.hass, self._on_live_tick, LIVE_INTERVAL, cancel_on_shutdown=True
            )

    @callback
    def async_stop(self) -> None:
        """Stop polling and withdraw this entry's repair issues.

        A read that is still under way may finish after this; ``_stopped``
        keeps it from raising an issue or a timer again.
        """
        self._stopped = True
        if self._unsub_live is not None:
            self._unsub_live()
            self._unsub_live = None
        self._cancel_key_retry()
        self._live_after_command.async_stop()
        self._full_after_command.async_stop()
        self._end_grace()
        self._set_issue("official_key_invalid", False)
        self._set_issue("official_partner_key_invalid", False)

    @property
    def is_stopped(self) -> bool:
        return self._stopped

    @callback
    def async_create_task(self, target: Coroutine[Any, Any, None], name: str) -> None:
        """Run in the background; cancelled when the entry is unloaded."""
        self._entry.async_create_background_task(self.hass, target, name)

    # ── Live state ────────────────────────────────────────────────────

    @callback
    def _on_live_tick(self, _now: datetime) -> None:
        if self._is_key_resting or self._live_lock.locked():
            return
        self._entry.async_create_background_task(
            self.hass, self.async_poll_live(), "orion_sleep official live state"
        )

    async def async_poll_live(self) -> None:
        """Read the live state of every bed now and update the entities."""
        if self._is_key_resting:
            return
        try:
            await self._read_live(tests_key=True)
        except OfficialAuthError:
            self._on_key_refused()
        self._coordinator.async_update_listeners()

    async def _read_live(self, tests_key: bool = False) -> None:
        coordinator = self._coordinator
        async with self._live_lock:
            for device_id in self._device_ids():
                live = await self._read(
                    f"live:{device_id}",
                    self._client.get_live(device_id),
                    normalize.normalize_live,
                    tests_key=tests_key,
                )
                if live is not None:
                    coordinator.live_devices[device_id] = live

    def _device_ids(self) -> list[str]:
        return [d["id"] for d in self._coordinator.devices if d.get("id")]

    # ── Around commands ───────────────────────────────────────────────

    @callback
    def async_note_command(self, changed: tuple[str, ...]) -> None:
        """The app accepted a command: earlier readings of ``changed`` are old."""
        if self._stopped:
            return
        self.commands += 1
        self._commanded.update(dict.fromkeys(changed, self.commands))
        if self._unsub_grace is None:
            self._unsub_grace = async_call_later(
                self.hass,
                PUBLISH_GRACE,
                HassJob(self._on_grace_over, cancel_on_shutdown=True),
            )

    @callback
    def async_read_after_command(self, live_only: bool) -> None:
        """Read the effect of a command without keeping the caller waiting."""
        if not self._stopped:
            reads = self._live_after_command if live_only else self._full_after_command
            reads.async_request()

    @callback
    def async_read_after_command_done(self, commands: int) -> None:
        """Publish the result. What is still old by now becomes unknown."""
        if commands == self.commands and not (
            self._live_after_command.is_running or self._full_after_command.is_running
        ):
            self._end_grace()
        self._coordinator.async_update_listeners()

    @property
    def is_awaiting_state(self) -> bool:
        """Whether controls with an old reading should wait before saying so."""
        return self._unsub_grace is not None

    @callback
    def _on_grace_over(self, _now: datetime) -> None:
        self._unsub_grace = None
        self._coordinator.async_update_listeners()

    @callback
    def _end_grace(self) -> None:
        if self._unsub_grace is not None:
            self._unsub_grace()
            self._unsub_grace = None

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

        await self._read_app()
        if self._unsub_key_retry is None:
            try:
                await self._read_owner(data)
            except OfficialAuthError:
                self._on_key_refused()
        if not self._coordinator.devices:
            await self._devices_from_app()
        await self._read_partner(data)
        self._plan_next_refresh()
        return data

    async def _read_owner(self, data: dict) -> None:
        """Everything the owner's key gives.

        Only the first read tests the key. If that one is accepted, a 401 for
        another part is a fault of that part.
        """
        coordinator = self._coordinator
        client = self._client

        payload = await self._read(
            "devices",
            client.get_devices(),
            lambda raw: (normalize.normalize_devices(raw), normalize.account_id(raw)),
            tests_key=True,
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
                async with asyncio.timeout(APP_TIMEOUT):
                    await self._coordinator.async_read_partner_insights(data)
            except TimeoutError:
                _LOGGER.warning("Failed to fetch partner insights: timeout")
            return
        try:
            insights = await self._read(
                PARTNER_INSIGHTS,
                self._get_insights(self.partner_client),
                self._parse_insights,
                tests_key=True,
            )
        except OfficialAuthError:
            if self._partner_refused_since is None:
                self._partner_refused_since = monotonic()
            if not self._is_refusal_confirmed(self._partner_refused_since):
                self._retry_wanted = True
                return
            data["insights_partner"] = {}
            self._set_issue("official_partner_key_invalid", True)
            return
        if insights is not None:
            data["insights_partner"] = insights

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

    # ── App API (still used for control) ──────────────────────────────

    async def _read_app(self) -> None:
        """Keep the app login usable and read the schedule that controls write.

        Readings do not depend on any of this, so nothing here fails the refresh.
        """
        coordinator = self._coordinator
        client = coordinator.api_client
        try:
            async with asyncio.timeout(APP_TIMEOUT):
                if coordinator.user_id:
                    await client.ensure_valid_token()
                else:
                    user = await client.get_current_user()
                    if not user.get("id"):
                        raise KeyError("id")
                    coordinator.user, coordinator.user_id = user, user["id"]
            commands = self.commands
            async with asyncio.timeout(APP_TIMEOUT):
                schedules = await client.get_sleep_schedules()
            today = (schedules.get("today_sleep_schedule") or {}).get(
                coordinator.user_id
            ) or {}
            schedule = {k: today[k] for k in _APP_SCHEDULE_FIELDS if k in today}
        except _APP_ERRORS as err:
            if isinstance(err, OrionAuthError):
                self.async_start_app_login()
            if APP_SCHEDULE not in self._failing_since:
                _LOGGER.warning(
                    "Orion app login or schedule could not be read (%s); "
                    "schedule controls will stop showing a value",
                    type(err).__name__,
                )
            self._failing_since.setdefault(APP_SCHEDULE, monotonic())
            self._retry_wanted = True
            return
        self._failing_since.pop(APP_SCHEDULE, None)
        self._read_at[APP_SCHEDULE] = monotonic()
        self._commands_before[APP_SCHEDULE] = commands
        self.app_schedule = schedule

    @callback
    def async_start_app_login(self) -> None:
        """Ask the user to sign in to the app account again."""
        if not self._stopped:
            self._entry.async_start_reauth(self.hass)

    async def _devices_from_app(self) -> None:
        """Bed list for creating entities while the official API gives none.

        Without it a refused key would stop the whole setup, including the
        options menu in which the key can be replaced or removed.
        """
        try:
            async with asyncio.timeout(APP_TIMEOUT):
                devices = await self._coordinator.api_client.list_devices()
        except (OrionApiError, TimeoutError) as err:
            raise UpdateFailed(
                f"No bed list from either Orion API ({type(err).__name__})"
            ) from err
        self._coordinator.devices = util.dedupe_devices_by_id(devices)

    # ── Results and problems ──────────────────────────────────────────

    async def _read(
        self,
        source: str,
        request: Awaitable[dict],
        parse: Callable[[Any], _T],
        *,
        tests_key: bool = False,
    ) -> _T | None:
        """Run one read. None means it failed.

        With ``tests_key`` a 401 is raised, as it may concern the key itself.
        """
        commands = self.commands
        try:
            result = parse(await request)
        except (OfficialApiError, normalize.UnexpectedShape) as err:
            if tests_key and isinstance(err, OfficialAuthError):
                self._failing_since.setdefault(source, monotonic())
                raise
            if tests_key and isinstance(err, OfficialForbiddenError):
                self._on_read_accepted(source)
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
        self._on_read_accepted(source)
        if self._failing_since.pop(source, None) is not None:
            _LOGGER.info(
                "Official Orion API: reading %s works again", source.partition(":")[0]
            )
        self._read_at[source] = monotonic()
        self._commands_before[source] = commands
        return result

    @property
    def _is_key_resting(self) -> bool:
        """After a 401, nothing but the planned retry may use the key."""
        return self.auth_failed or self._unsub_key_retry is not None

    @staticmethod
    def _is_refusal_confirmed(since: float) -> bool:
        # A second of slack, as timers and clocks do not agree exactly.
        return monotonic() - since >= KEY_CONFIRM_DELAY - 1

    @callback
    def _on_key_refused(self) -> None:
        """Handle a 401: plan a retry, and believe it if this was the retry."""
        if self._stopped:
            return
        if self._refused_since is None:
            self._refused_since = monotonic()
            _LOGGER.warning("The official Orion API answered 401; checking again soon")
        elif not self.auth_failed and self._is_refusal_confirmed(self._refused_since):
            _LOGGER.error(
                "The official Orion API refused the API key; replace or remove it "
                "in the integration's Configure menu"
            )
            self.auth_failed = True
            self._set_issue("official_key_invalid", True)

        # With polling disabled, one retry settles the matter; no more after that.
        if self._unsub_key_retry is None and not (
            self.auth_failed and self._entry.pref_disable_polling
        ):
            self._unsub_key_retry = async_call_later(
                self.hass,
                KEY_RETRY_INTERVAL if self.auth_failed else KEY_CONFIRM_DELAY,
                HassJob(self._on_key_retry, cancel_on_shutdown=True),
            )

    @callback
    def _on_key_retry(self, _now: datetime) -> None:
        """Try the key with a full refresh, which stops at the first 401."""
        self._unsub_key_retry = None
        self._entry.async_create_background_task(
            self.hass, self._coordinator.async_refresh(), "orion_sleep key retry"
        )

    @callback
    def _on_read_accepted(self, source: str) -> None:
        """The key behind this read is good, even if it may not read this part.

        A retry that is still planned stays: the refresh that met the 401 was
        cut short, and the retry makes up for it.
        """
        if source == PARTNER_INSIGHTS:
            self._partner_refused_since = None
            self._set_issue("official_partner_key_invalid", False)
        elif self._refused_since is not None:
            self._refused_since = None
            self.auth_failed = False
            self._set_issue("official_key_invalid", False)

    @callback
    def _cancel_key_retry(self) -> None:
        if self._unsub_key_retry is not None:
            self._unsub_key_retry()
            self._unsub_key_retry = None

    def _set_issue(self, key: str, active: bool) -> None:
        issue_id = f"{key}_{self._entry.entry_id}"
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if self._stopped:
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=key,
        )

    # ── State for entities ────────────────────────────────────────────

    def is_available(self, source: str, device_id: str) -> bool:
        """Whether values of ``source`` are present and not too old."""
        if self.auth_failed and source != APP_SCHEDULE:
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

    def is_newer_than_commands(
        self, source: str, device_id: str, changed_by: tuple[str, ...]
    ) -> bool:
        """Whether ``source`` was read after the last command that matters."""
        if source == "live":
            source = f"live:{device_id}"
        before = self._commands_before.get(source, 0)
        return all(self._commanded.get(what, 0) <= before for what in changed_by)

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
