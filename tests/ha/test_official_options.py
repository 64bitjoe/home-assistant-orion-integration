"""Adding, replacing and removing official API keys in the options flow."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import TextSelectorType

from tests import official_fixtures as fx

from .conftest import KEY, PARTNER_KEY, make_entry, setup
from .registry import identity

BEFORE = json.loads(
    pathlib.Path(__file__).with_name("identity_e53404d.json").read_text()
)
BEFORE_STATES = BEFORE.pop("states")
STRINGS = json.loads(
    (
        pathlib.Path(__file__).parents[2]
        / "custom_components/orion_sleep/translations/en.json"
    ).read_text()
)["options"]


async def open_step(hass, entry, step):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    assert menu["type"] is FlowResultType.MENU
    for option in menu["menu_options"]:
        assert option in STRINGS["step"]["init"]["menu_options"]
    assert step in menu["menu_options"]
    return await hass.config_entries.options.async_configure(
        menu["flow_id"], {"next_step_id": step}
    )


async def submit(hass, entry, step, data):
    form = await open_step(hass, entry, step)
    assert form["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(form["flow_id"], data)
    await hass.async_block_till_done()
    return result


async def menu_options(hass, entry):
    menu = await hass.config_entries.options.async_init(entry.entry_id)
    return menu["menu_options"]


async def test_add_replace_and_remove(hass, clouds, ws_sync):
    options = {"scan_interval": 900, "insights_days": 5}
    entry = make_entry(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    await setup(hass, entry)
    original_data = dict(entry.data)
    assert await menu_options(hass, entry) == [
        "settings",
        "link_partner",
        "official_key",
    ]

    # Add
    ws_sync.reset_mock()
    result = await submit(hass, entry, "official_key", {"api_key": f"  {KEY}\n"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data == {**original_data, "official_api_key": KEY}
    assert entry.options == options
    assert KEY not in entry.title
    assert entry.runtime_data.official is not None
    assert not ws_sync.called
    assert identity(hass, entry) == BEFORE
    assert hass.states.get("number.invented_bed_led_brightness").state == "40"

    # Partner
    result = await submit(hass, entry, "official_partner_key", {"api_key": PARTNER_KEY})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.states.get("sensor.side_b_heart_rate_zone_b").state == "66"
    assert await menu_options(hass, entry) == [
        "settings",
        "link_partner",
        "official_key",
        "remove_official_key",
        "official_partner_key",
        "remove_official_partner_key",
    ]
    result = await submit(hass, entry, "remove_official_partner_key", {})
    assert entry.data == {**original_data, "official_api_key": KEY}
    await submit(hass, entry, "official_partner_key", {"api_key": PARTNER_KEY})

    # Replace
    clouds.key_user["os_second"] = fx.OWNER_ID
    clouds.devices["os_second"] = clouds.devices[KEY]
    clouds.insights["os_second"] = clouds.insights[KEY]
    clouds.calls.clear()
    await submit(hass, entry, "official_key", {"api_key": "os_second"})
    assert {c[2] for c in clouds.official_calls()} == {"os_second", PARTNER_KEY}

    # Remove: exactly as it was
    result = await submit(hass, entry, "remove_official_key", {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data == original_data
    assert entry.options == options
    assert entry.runtime_data.official is None
    assert ws_sync.called
    assert identity(hass, entry) == BEFORE
    assert {s.entity_id: s.state for s in hass.states.async_all()} == BEFORE_STATES


async def test_key_field_is_a_password_field(hass, clouds):
    entry = make_entry(hass)
    await setup(hass, entry)
    form = await open_step(hass, entry, "official_key")
    (selector,) = form["data_schema"].schema.values()
    assert selector.config["type"] == TextSelectorType.PASSWORD
    (marker,) = form["data_schema"].schema
    assert marker.description is None  # nothing is pre-filled


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "invalid_api_key"),
        (403, "key_forbidden"),
        (404, "unknown"),
        (429, "rate_limited"),
        (500, "api_unavailable"),
        (503, "api_unavailable"),
    ],
)
async def test_refused_keys_are_not_stored(hass, clouds, status, error):
    entry = make_entry(hass)
    await setup(hass, entry)
    clouds.fail["/v1/devices"] = (status, {})
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert error in STRINGS["error"]
    assert "official_api_key" not in entry.data
    # The same form accepts a second try.
    clouds.fail.clear()
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"api_key": KEY}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("key", ["", "os_", "sk_123", "os_a b", "os_a\r\nX: y"])
async def test_malformed_key_is_never_sent(hass, clouds, key):
    entry = make_entry(hass)
    await setup(hass, entry)
    result = await submit(hass, entry, "official_key", {"api_key": key})
    assert result["errors"] == {"base": "invalid_key_format"}
    assert clouds.official_calls() == []


async def test_timeout(hass, clouds):
    entry = make_entry(hass)
    await setup(hass, entry)
    clouds.raise_for["/v1/devices"] = TimeoutError()
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_key_for_another_bed(hass, clouds):
    entry = make_entry(hass)
    await setup(hass, entry)
    clouds.devices[KEY] = fx.devices(device_id=fx.OTHER_DEVICE_ID)
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["errors"] == {"base": "bed_not_found"}


@pytest.mark.parametrize("serial", ["ANOTHER-SERIAL", None])
@pytest.mark.parametrize("loaded", [True, False])
async def test_serial_number_must_match(hass, clouds, serial, loaded):
    """Controls address the bed by its serial number."""
    entry = make_entry(hass)
    await setup(hass, entry)
    if not loaded:
        await hass.config_entries.async_unload(entry.entry_id)
    clouds.devices[KEY]["devices"][0]["serial_number"] = serial
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "serial_mismatch"}
    assert "serial_mismatch" in STRINGS["error"]
    assert "official_api_key" not in entry.data


async def test_partners_key_in_the_owners_place(hass, clouds):
    clouds.app_user_id = fx.OWNER_ID  # both APIs using the same ids
    entry = make_entry(hass)
    await setup(hass, entry)
    result = await submit(hass, entry, "official_key", {"api_key": PARTNER_KEY})
    assert result["errors"] == {"base": "wrong_account"}


async def test_unrelated_user_ids_do_not_block_the_key(hass, clouds):
    """If the two APIs should number people differently, the bed decides."""
    entry = make_entry(hass)
    await setup(hass, entry)
    text = json.dumps(clouds.devices[KEY]).replace(fx.OWNER_ID, "other-numbering")
    clouds.devices[KEY] = json.loads(text)
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_partner_key_must_be_another_account(hass, clouds):
    entry = make_entry(hass, official_api_key=KEY)
    await setup(hass, entry)
    result = await submit(hass, entry, "official_partner_key", {"api_key": KEY})
    assert result["errors"] == {"base": "same_account"}
    clouds.key_user["os_owner_two"] = fx.OWNER_ID
    clouds.devices["os_owner_two"] = copy.deepcopy(clouds.devices[KEY])
    result = await submit(
        hass, entry, "official_partner_key", {"api_key": "os_owner_two"}
    )
    assert result["errors"] == {"base": "same_account"}


async def test_dead_key_can_be_replaced_after_a_restart(hass, clouds):
    clouds.bad_keys.add("os_dead")
    entry = make_entry(hass, official_api_key="os_dead")
    await setup(hass, entry)
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hass.states.get("number.invented_bed_led_brightness").state == "40"


async def test_key_can_be_checked_while_the_entry_is_not_loaded(hass, clouds):
    entry = make_entry(hass, official_api_key="os_dead")
    await setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    assert not hasattr(entry, "runtime_data")
    clouds.devices[KEY] = fx.devices(device_id=fx.OTHER_DEVICE_ID)
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["errors"] == {"base": "bed_not_found"}
    clouds.devices[KEY] = fx.devices()
    result = await submit(hass, entry, "official_key", {"api_key": KEY})
    assert result["type"] is FlowResultType.CREATE_ENTRY


LINKED_PARTNER = {
    "auth_method": "email",
    "auth_value": "partner@example.com",
    "access_token": "p-access",
    "refresh_token": "p-refresh",
    "expires_at": 9e12,
}


@pytest.mark.parametrize(
    "linked",
    [
        {"official_api_key": KEY, "official_partner_api_key": PARTNER_KEY},
        {"official_api_key": KEY, "partner": LINKED_PARTNER},
        {"partner": LINKED_PARTNER},
        {},
    ],
)
async def test_new_app_login_keeps_keys_and_partner(hass, clouds, linked):
    entry = make_entry(hass, **linked)
    await setup(hass, entry)
    before = dict(entry.data)
    answer = clouds.app

    async def app(method, url, data):
        response = await answer(method, url, data)
        if url.path == "/v1/auth/verify":
            session = {"access_token": "n", "refresh_token": "n", "expires_at": 9e12}
            response._response = json.dumps({"response": {"session": session}}).encode()
        return response

    for mock in clouds.mocker._mocks:
        if mock.side_effect == answer:
            mock.side_effect = app
    flow = await entry.start_reauth_flow(hass)
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    flow = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"code": "123456"}
    )
    await hass.async_block_till_done()
    assert flow["reason"] == "reauth_successful"
    new_login = {"access_token": "n", "refresh_token": "n", "expires_at": 9e12}
    assert entry.data == {**before, **new_login}
