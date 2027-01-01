"""Config flow for Orion Sleep integration."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import OrionApiClient, OrionApiError, OrionAuthError, OrionConnectionError
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_AUTH_METHOD,
    CONF_AUTH_VALUE,
    CONF_EXPIRES_AT,
    CONF_INSIGHTS_DAYS,
    CONF_OFFICIAL_API_KEY,
    CONF_OFFICIAL_PARTNER_API_KEY,
    CONF_PARTNER,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_INSIGHTS_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)
from .official_api import (
    OfficialApiClient,
    OfficialApiError,
    OfficialAuthError,
    OfficialConnectionError,
    OfficialForbiddenError,
    OfficialRateLimitError,
    OfficialUnavailableError,
    looks_like_key,
)
from .official_normalize import (
    UnexpectedShape,
    account_id,
    normalize_devices,
    other_account_ids,
)

_LOGGER = logging.getLogger(__name__)

AUTH_METHOD_EMAIL = "email"
AUTH_METHOD_PHONE = "phone"

# Orion's auth endpoint requires a full US phone number including the leading
# country code ("1"), e.g. 15132015808. Anything shorter is rejected server-side.
_PHONE_RE = re.compile(r"^1\d{10}$")


def _normalize_phone(raw: str) -> str:
    """Strip spaces, dashes, parens and a leading + from a phone number."""
    return re.sub(r"[\s\-\(\)\+]", "", raw or "")


class OrionSleepConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Orion Sleep."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._auth_method: str | None = None
        self._auth_value: str | None = None
        self._reauth_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OrionSleepOptionsFlow:
        """Return the options flow handler."""
        return OrionSleepOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: User picks login method (email or phone)."""
        if user_input is not None:
            self._auth_method = user_input[CONF_AUTH_METHOD]
            if self._auth_method == AUTH_METHOD_EMAIL:
                return await self.async_step_email()
            return await self.async_step_phone()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTH_METHOD, default=AUTH_METHOD_EMAIL): vol.In(
                        {
                            AUTH_METHOD_EMAIL: "Email",
                            AUTH_METHOD_PHONE: "Phone",
                        }
                    ),
                }
            ),
        )

    async def _async_send_code(self, auth_value: str) -> ConfigFlowResult | None:
        """Send verification code. Returns None on success, or a step result with errors."""
        self._auth_value = auth_value.strip()

        unique_id = self._auth_value.lower()
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()

        session = async_get_clientsession(self.hass)
        client = OrionApiClient(session=session)

        email = self._auth_value if self._auth_method == AUTH_METHOD_EMAIL else None
        phone = self._auth_value if self._auth_method == AUTH_METHOD_PHONE else None
        success = await client.request_auth_code(email=email, phone=phone)
        if not success:
            raise OrionConnectionError("API returned success=false")
        return None

    async def async_step_email(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1a: User enters email address."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                result = await self._async_send_code(user_input["email"])
                if result is None:
                    return await self.async_step_verify()
            except OrionConnectionError:
                errors["base"] = "cannot_connect"
            except OrionApiError:
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="email",
            data_schema=vol.Schema(
                {
                    vol.Required("email"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_phone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1b: User enters phone number."""
        errors: dict[str, str] = {}
        phone_default = ""

        if user_input is not None:
            raw = user_input.get("phone", "")
            phone_default = raw
            phone = _normalize_phone(raw)
            if not _PHONE_RE.match(phone):
                _LOGGER.debug(
                    "Rejected phone number %r (normalized: %r) — must be 11 digits starting with 1",
                    raw,
                    phone,
                )
                errors["base"] = "invalid_phone"
            else:
                try:
                    result = await self._async_send_code(phone)
                    if result is None:
                        return await self.async_step_verify()
                except OrionConnectionError:
                    errors["base"] = "cannot_connect"
                except OrionApiError:
                    errors["base"] = "unknown"

        return self.async_show_form(
            step_id="phone",
            data_schema=vol.Schema(
                {
                    vol.Required("phone", default=phone_default): str,
                }
            ),
            errors=errors,
        )

    async def async_step_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: User enters the verification code."""
        errors: dict[str, str] = {}

        if user_input is not None:
            code = user_input["code"].strip()

            session = async_get_clientsession(self.hass)
            client = OrionApiClient(session=session)

            try:
                email = (
                    self._auth_value if self._auth_method == AUTH_METHOD_EMAIL else None
                )
                phone = (
                    self._auth_value if self._auth_method == AUTH_METHOD_PHONE else None
                )
                tokens = await client.verify_auth_code(
                    code=code, email=email, phone=phone
                )
            except OrionAuthError:
                errors["base"] = "invalid_code"
            except OrionConnectionError:
                errors["base"] = "cannot_connect"
            except OrionApiError:
                errors["base"] = "unknown"
            else:
                data = {
                    CONF_AUTH_METHOD: self._auth_method,
                    CONF_AUTH_VALUE: self._auth_value,
                    CONF_ACCESS_TOKEN: tokens["access_token"],
                    CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    CONF_EXPIRES_AT: tokens["expires_at"],
                }

                if self._reauth_entry:
                    # It is the same account again, so keep what was added to it.
                    for key in (
                        CONF_PARTNER,
                        CONF_OFFICIAL_API_KEY,
                        CONF_OFFICIAL_PARTNER_API_KEY,
                    ):
                        if key in self._reauth_entry.data:
                            data[key] = self._reauth_entry.data[key]
                    self.hass.config_entries.async_update_entry(
                        self._reauth_entry, data=data
                    )
                    await self.hass.config_entries.async_reload(
                        self._reauth_entry.entry_id
                    )
                    return self.async_abort(reason="reauth_successful")

                return self.async_create_entry(
                    title=f"Orion Sleep ({self._auth_value})",
                    data=data,
                )

        return self.async_show_form(
            step_id="verify",
            data_schema=vol.Schema(
                {
                    vol.Required("code"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth triggered by ConfigEntryAuthFailed."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        self._auth_method = entry_data.get(CONF_AUTH_METHOD)
        self._auth_value = entry_data.get(CONF_AUTH_VALUE)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm reauth and send a new verification code."""
        errors: dict[str, str] = {}

        if user_input is not None:
            session = async_get_clientsession(self.hass)
            client = OrionApiClient(session=session)

            try:
                email = (
                    self._auth_value if self._auth_method == AUTH_METHOD_EMAIL else None
                )
                phone = (
                    self._auth_value if self._auth_method == AUTH_METHOD_PHONE else None
                )
                success = await client.request_auth_code(email=email, phone=phone)
                if success:
                    return await self.async_step_verify()
                errors["base"] = "cannot_connect"
            except OrionConnectionError:
                errors["base"] = "cannot_connect"
            except OrionApiError:
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
            errors=errors,
        )


_OFFICIAL_KEY_SCHEMA = vol.Schema(
    {
        vol.Required("api_key"): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
        )
    }
)

# Checked in order, so subclasses come before OfficialApiError.
_OFFICIAL_ERRORS: tuple[tuple[type[Exception], str], ...] = (
    (OfficialAuthError, "invalid_api_key"),
    (OfficialForbiddenError, "key_forbidden"),
    (OfficialRateLimitError, "rate_limited"),
    (OfficialUnavailableError, "api_unavailable"),
    (OfficialConnectionError, "cannot_connect"),
    (OfficialApiError, "unknown"),
    (UnexpectedShape, "unknown"),
)


class OrionSleepOptionsFlow(OptionsFlow):
    """Options flow: settings, partner account, official API keys."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._config_entry = config_entry
        self._p_method: str | None = None
        self._p_value: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Top-level menu."""
        options = ["settings", "link_partner"]
        if self._config_entry.data.get(CONF_PARTNER):
            options.append("remove_partner")
        options.append("official_key")
        if self._config_entry.data.get(CONF_OFFICIAL_API_KEY):
            options += ["remove_official_key", "official_partner_key"]
            if self._config_entry.data.get(CONF_OFFICIAL_PARTNER_API_KEY):
                options.append("remove_official_partner_key")
        return self.async_show_menu(step_id="init", menu_options=options)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit poll interval + insights days (the original options form)."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_interval = self._config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        current_insights_days = self._config_entry.options.get(
            CONF_INSIGHTS_DAYS, DEFAULT_INSIGHTS_DAYS
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SCAN_INTERVAL, default=current_interval): vol.All(
                        vol.Coerce(int), vol.Range(min=60, max=3600)
                    ),
                    vol.Required(
                        CONF_INSIGHTS_DAYS, default=current_insights_days
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
                }
            ),
        )

    async def async_step_link_partner(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the partner's login method."""
        if user_input is not None:
            self._p_method = user_input[CONF_AUTH_METHOD]
            if self._p_method == AUTH_METHOD_EMAIL:
                return await self.async_step_partner_email()
            return await self.async_step_partner_phone()
        return self.async_show_form(
            step_id="link_partner",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTH_METHOD, default=AUTH_METHOD_EMAIL): vol.In(
                        {AUTH_METHOD_EMAIL: "Email", AUTH_METHOD_PHONE: "Phone"}
                    )
                }
            ),
        )

    async def _partner_send_code(self, value: str) -> None:
        """Send a verification code to the partner account."""
        self._p_value = value.strip()
        client = OrionApiClient(session=async_get_clientsession(self.hass))
        email = self._p_value if self._p_method == AUTH_METHOD_EMAIL else None
        phone = self._p_value if self._p_method == AUTH_METHOD_PHONE else None
        success = await client.request_auth_code(email=email, phone=phone)
        if not success:
            raise OrionConnectionError("API returned success=false")

    async def async_step_partner_email(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                await self._partner_send_code(user_input["email"])
                return await self.async_step_partner_verify()
            except OrionConnectionError:
                errors["base"] = "cannot_connect"
            except OrionApiError:
                errors["base"] = "unknown"
        return self.async_show_form(
            step_id="partner_email",
            data_schema=vol.Schema({vol.Required("email"): str}),
            errors=errors,
        )

    async def async_step_partner_phone(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        phone_default = ""
        if user_input is not None:
            raw = user_input.get("phone", "")
            phone_default = raw
            phone = _normalize_phone(raw)
            if not _PHONE_RE.match(phone):
                errors["base"] = "invalid_phone"
            else:
                try:
                    await self._partner_send_code(phone)
                    return await self.async_step_partner_verify()
                except OrionConnectionError:
                    errors["base"] = "cannot_connect"
                except OrionApiError:
                    errors["base"] = "unknown"
        return self.async_show_form(
            step_id="partner_phone",
            data_schema=vol.Schema({vol.Required("phone", default=phone_default): str}),
            errors=errors,
        )

    async def async_step_partner_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            client = OrionApiClient(session=async_get_clientsession(self.hass))
            email = self._p_value if self._p_method == AUTH_METHOD_EMAIL else None
            phone = self._p_value if self._p_method == AUTH_METHOD_PHONE else None
            try:
                tokens = await client.verify_auth_code(
                    code=user_input["code"].strip(), email=email, phone=phone
                )
            except OrionAuthError:
                errors["base"] = "invalid_code"
            except OrionConnectionError:
                errors["base"] = "cannot_connect"
            except OrionApiError:
                errors["base"] = "unknown"
            else:
                partner = {
                    CONF_AUTH_METHOD: self._p_method,
                    CONF_AUTH_VALUE: self._p_value,
                    CONF_ACCESS_TOKEN: tokens["access_token"],
                    CONF_REFRESH_TOKEN: tokens["refresh_token"],
                    CONF_EXPIRES_AT: tokens["expires_at"],
                }
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={**self._config_entry.data, CONF_PARTNER: partner},
                )
                # Reload is load-bearing: the coordinator builds its partner
                # client once in __init__ from entry.data, and a data-only
                # update won't trigger the (options-only) reload guard.
                await self.hass.config_entries.async_reload(
                    self._config_entry.entry_id
                )
                return self.async_create_entry(
                    title="", data=dict(self._config_entry.options)
                )
        return self.async_show_form(
            step_id="partner_verify",
            data_schema=vol.Schema({vol.Required("code"): str}),
            errors=errors,
        )

    async def async_step_remove_partner(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm + remove the linked partner account."""
        if user_input is not None:
            new_data = {
                k: v for k, v in self._config_entry.data.items() if k != CONF_PARTNER
            }
            self.hass.config_entries.async_update_entry(
                self._config_entry, data=new_data
            )
            await self.hass.config_entries.async_reload(self._config_entry.entry_id)
            return self.async_create_entry(
                title="", data=dict(self._config_entry.options)
            )
        return self.async_show_form(
            step_id="remove_partner", data_schema=vol.Schema({})
        )

    # ── Official API keys ─────────────────────────────────────────────

    async def async_step_official_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add or replace the owner's official API key."""
        return await self._async_key_step(
            "official_key", CONF_OFFICIAL_API_KEY, user_input
        )

    async def async_step_official_partner_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add or replace the partner's official API key."""
        return await self._async_key_step(
            "official_partner_key", CONF_OFFICIAL_PARTNER_API_KEY, user_input
        )

    async def async_step_remove_official_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go back to the app API. The partner key is of no use without this one."""
        if user_input is None:
            return self.async_show_form(
                step_id="remove_official_key", data_schema=vol.Schema({})
            )
        return await self._async_store_keys(
            {CONF_OFFICIAL_API_KEY: None, CONF_OFFICIAL_PARTNER_API_KEY: None}
        )

    async def async_step_remove_official_partner_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Forget the partner's official API key."""
        if user_input is None:
            return self.async_show_form(
                step_id="remove_official_partner_key", data_schema=vol.Schema({})
            )
        return await self._async_store_keys({CONF_OFFICIAL_PARTNER_API_KEY: None})

    async def _async_key_step(
        self, step_id: str, field: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key = user_input["api_key"].strip()
            error = await self._async_check_key(key, field)
            if error is None:
                return await self._async_store_keys({field: key})
            errors["base"] = error
        return self.async_show_form(
            step_id=step_id, data_schema=_OFFICIAL_KEY_SCHEMA, errors=errors
        )

    async def _async_store_keys(self, changes: dict[str, str | None]) -> ConfigFlowResult:
        """Write the keys to entry.data (None removes one) and reload."""
        data = {**self._config_entry.data, **changes}
        for field, value in changes.items():
            if value is None:
                data.pop(field)
        self.hass.config_entries.async_update_entry(self._config_entry, data=data)
        # As for the partner account: a data-only change does not reload by itself.
        await self.hass.config_entries.async_reload(self._config_entry.entry_id)
        return self.async_create_entry(title="", data=dict(self._config_entry.options))

    async def _async_check_key(self, key: str, field: str) -> str | None:
        """Try the key with one read. Returns an error name, or None if it fits."""
        if not looks_like_key(key):
            return "invalid_key_format"
        is_partner = field == CONF_OFFICIAL_PARTNER_API_KEY
        other_field = CONF_OFFICIAL_API_KEY if is_partner else CONF_OFFICIAL_PARTNER_API_KEY
        if key == self._config_entry.data.get(other_field):
            return "same_account"

        client = OfficialApiClient(async_get_clientsession(self.hass), key)
        try:
            payload = await client.get_devices()
            serials = {
                d.get("id"): d.get("serial_number") for d in normalize_devices(payload)
            }
        except (OfficialApiError, UnexpectedShape) as err:
            return next(name for cls, name in _OFFICIAL_ERRORS if isinstance(err, cls))

        seen = serials.keys()
        coordinator = getattr(self._config_entry, "runtime_data", None)
        loaded = (
            {d["id"]: d.get("serial_number") for d in coordinator.devices}
            if coordinator
            else {}
        )
        configured = loaded or self._registered_beds()
        if loaded and not is_partner:
            # Every bed in use must be there, or its entities would go dead.
            if not loaded.keys() <= seen:
                return "bed_not_found"
        elif not configured.keys() & seen:
            return "bed_not_found"
        # Controls reach the bed by this number. A partner key is not used for them.
        if not is_partner and any(
            serial and serials[bed] != serial
            for bed, serial in configured.items()
            if bed in seen
        ):
            return "serial_mismatch"

        if coordinator is None:
            return None
        owner_id = account_id(payload)
        if is_partner:
            official = coordinator.official
            if official and owner_id and owner_id == official.user_id:
                return "same_account"
        elif coordinator.user_id in other_account_ids(payload):
            # The signed-in app user is listed as somebody else, so this key
            # belongs to another person on the bed.
            return "wrong_account"
        return None

    def _registered_beds(self) -> dict[str, str | None]:
        """Ids and serial numbers from earlier runs, for an entry not loaded."""
        devices = dr.async_entries_for_config_entry(
            dr.async_get(self.hass), self._config_entry.entry_id
        )
        return {
            identifier: device.serial_number
            for device in devices
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
