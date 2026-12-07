"""Every branch of the setup wizard, the re-authentication and the options."""

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.network import NoURLAvailableError

from custom_components.nuki_ng.constants import CONF_WEBHOOK_ID, DOMAIN

from .conftest import (
    BRIDGE,
    HARDWARE_ID,
    TOKEN,
    WEB_TOKEN,
    Reply,
    connect_error,
    make_entry,
    setup_entry,
)

FORM = {"address": BRIDGE, "token": TOKEN, "hass_url": "", "name": "", "update_seconds": 30}


@pytest.fixture
def no_setup():
    with patch("custom_components.nuki_ng.async_setup_entry", return_value=True) as mock:
        yield mock


async def _submit(hass, **fields):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    return await hass.config_entries.flow.async_configure(flow["flow_id"], {**FORM, **fields})


def _default(form, key):
    for marker in form["data_schema"].schema:
        if marker == key:
            return marker.default()
    raise KeyError(key)


async def test_form_is_prefilled_with_discovered_bridge_and_http_url(hass, fake):
    await async_process_ha_core_config(hass, {"internal_url": "http://192.168.1.10:8123"})
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert form["type"] is FlowResultType.FORM
    assert form["errors"] == {}
    assert _default(form, "address") == BRIDGE
    assert _default(form, "hass_url") == "http://192.168.1.10:8123"


async def test_discovery_skips_unset_ips_and_keeps_other_ports(hass, fake):
    fake.discovery = {"bridges": [{"ip": "0.0.0.0"}, {"ip": "10.0.0.7", "port": 8081}]}
    await async_process_ha_core_config(hass, {"internal_url": "https://ha.example.com"})
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert _default(form, "address") == "10.0.0.7:8081"
    # The bridge cannot call HTTPS, so no URL is proposed
    assert _default(form, "hass_url") == ""


async def test_discovery_failure_leaves_the_address_empty(hass, fake):
    fake.queue("/discover/bridges", Reply(500, text="down"))
    with patch("custom_components.nuki_ng.config_flow.get_url", side_effect=NoURLAvailableError):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert _default(form, "address") == ""
    # No URL configured at all
    assert _default(form, "hass_url") == ""


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"token": ""}, "no_token"),
        ({"address": ""}, "no_bridge_url"),
        ({"hass_url": "https://ha.example.com"}, "https_not_supported"),
    ],
)
async def test_input_errors(hass, fake, fields, error):
    result = await _submit(hass, **fields)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert fake.calls == [c for c in fake.calls if c[1] == "/discover/bridges"]


async def test_rejected_token(hass, fake):
    fake.auth_modes = set()
    result = await _submit(hass)
    assert result["errors"] == {"base": "invalid_bridge_token"}
    # auto mode tried every token kind
    assert len(fake.requests("/info")) == 3


async def test_bridge_unreachable(hass, fake):
    fake.queue("/info", connect_error())
    result = await _submit(hass)
    assert result["errors"] == {"base": "cannot_connect"}


async def test_bridge_without_devices(hass, fake):
    fake.devices = {}
    result = await _submit(hass)
    assert result["errors"] == {"base": "no_devices"}


async def test_web_token_rejected(hass, fake):
    fake.queue("/smartlock", Reply(401, text=""))
    result = await _submit(hass, web_token="wrong")
    assert result["errors"] == {"base": "invalid_web_token"}


async def test_bridge_entry_is_created(hass, fake, no_setup):
    result = await _submit(hass, web_token=WEB_TOKEN, hass_url=" http://192.168.1.10:8123/ ", update_seconds=45)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Haustür"
    assert result["result"].unique_id == str(HARDWARE_ID)
    data = result["data"]
    assert data["address"] == BRIDGE and data["token"] == TOKEN and data["web_token"] == WEB_TOKEN
    assert len(data[CONF_WEBHOOK_ID]) == 64
    assert result["options"] == {
        "hass_url": "http://192.168.1.10:8123",
        "update_seconds": 45,
        "auth_mode": "auto",
        "action_retries": 3,
    }
    assert no_setup.called


async def test_name_overrides_title(hass, fake, no_setup):
    result = await _submit(hass, name="Wohnung")
    assert result["title"] == "Wohnung"


async def test_web_only_entry(hass, fake, no_setup):
    result = await _submit(hass, address="", token="", web_token=WEB_TOKEN)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Haustür"
    assert result["result"].unique_id is None
    assert not fake.requests("/info")


async def test_same_bridge_cannot_be_added_twice(hass, fake, no_setup):
    make_entry().add_to_hass(hass)
    result = await _submit(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_the_token_and_reloads(hass, fake):
    entry = make_entry(data={"token": "old"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The bridge rejects the old token: setup fails and a reauth flow starts
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1 and flows[0]["context"]["source"] == "reauth"
    flow_id = flows[0]["flow_id"]

    form = await hass.config_entries.flow.async_configure(flow_id)
    assert form["step_id"] == "reauth_confirm"
    assert form["description_placeholders"] == {"name": "Haustür"}

    fake.auth_modes = set()
    bad = await hass.config_entries.flow.async_configure(flow_id, {"token": "still-wrong"})
    assert bad["errors"] == {"base": "invalid_bridge_token"}

    fake.auth_modes = {"encrypted"}
    done = await hass.config_entries.flow.async_configure(flow_id, {"token": TOKEN, "web_token": "new-web"})
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["token"] == TOKEN
    assert entry.data["web_token"] == "new-web"
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_with_token_of_other_bridge(hass, fake):
    entry = await setup_entry(hass)
    fake.info["ids"]["hardwareId"] = 42
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_bridge"
    assert entry.data["token"] == TOKEN


async def test_reauth_keeps_tokens_left_empty(hass, fake):
    entry = await setup_entry(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["token"] == TOKEN and entry.data["web_token"] == WEB_TOKEN


async def test_options_flow(hass, fake):
    entry = await setup_entry(hass, options={"watch_bridge_log": False})
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert form["step_id"] == "init"

    values = {"update_seconds": 60, "action_retries": 1, "auth_mode": "hashed", "firmware_check": False,
              "diagnostics": {"problem_log_level": "info", "logbook_entries": False}}
    bad = await hass.config_entries.options.async_configure(
        form["flow_id"], {**values, "hass_url": "https://ha.example.com"}
    )
    assert bad["errors"] == {"base": "https_not_supported"}

    done = await hass.config_entries.options.async_configure(bad["flow_id"], values)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {
        "hass_url": "",
        "update_seconds": 60,
        "action_retries": 1,
        "auth_mode": "hashed",
        "firmware_check": False,
        # a field missing from the section keeps the current value
        "watch_bridge_log": False,
        "problem_log_level": "info",
        "logbook_entries": False,
        "health_repairs": True,
    }
    # The entry was reloaded with the new options
    coordinator = entry.runtime_data
    assert coordinator.api.auth_mode == "hashed"
    assert coordinator.action_retries == 1
    assert coordinator.firmware_check is False


async def _reconfigure(hass, entry, **fields):
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    return await hass.config_entries.flow.async_configure(result["flow_id"], fields)


async def test_reconfigure_moves_the_bridge(hass, fake):
    entry = await setup_entry(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert _default(result, "address") == BRIDGE
    assert result["description_placeholders"] == {"name": "Haustür"}
    done = await hass.config_entries.flow.async_configure(result["flow_id"], {"address": " 192.168.1.60:8080 "})
    assert done["type"] is FlowResultType.ABORT
    assert done["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data["address"] == "192.168.1.60:8080"
    assert entry.data["token"] == TOKEN and entry.data["web_token"] == WEB_TOKEN
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.api.host == "192.168.1.60"
    assert "192.168.1.60" in fake.bridge_hosts


async def test_reconfigure_new_tokens(hass, fake):
    entry = await setup_entry(hass)
    done = await _reconfigure(hass, entry, address=BRIDGE, token=TOKEN, web_token="new-web")
    assert done["reason"] == "reconfigure_successful"
    assert entry.data["web_token"] == "new-web"


async def test_reconfigure_to_another_bridge_is_refused(hass, fake):
    entry = await setup_entry(hass)
    fake.info["ids"]["hardwareId"] = 42
    result = await _reconfigure(hass, entry, address="192.168.1.99")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_bridge"
    assert entry.data["address"] == BRIDGE


@pytest.mark.parametrize(
    ("data", "fields", "error"),
    [
        ({}, {"address": ""}, "no_bridge_url"),
        ({"token": "", "web_token": ""}, {"address": BRIDGE}, "no_token"),
    ],
)
async def test_reconfigure_input_errors(hass, fake, data, fields, error):
    entry = make_entry(data=data)
    entry.add_to_hass(hass)
    result = await _reconfigure(hass, entry, **fields)
    assert result["errors"] == {"base": error}


async def test_reconfigure_unreachable_bridge(hass, fake):
    entry = await setup_entry(hass)
    fake.queue("/info", connect_error())
    result = await _reconfigure(hass, entry, address="192.168.1.77")
    assert result["errors"] == {"base": "cannot_connect"}


async def test_web_only_entry_gets_a_bridge(hass, fake):
    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    done = await _reconfigure(hass, entry, address=BRIDGE, token=TOKEN)
    assert done["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.unique_id == str(HARDWARE_ID)
    assert entry.runtime_data.api.can_bridge()


async def test_web_only_entry_cannot_take_a_configured_bridge(hass, fake):
    make_entry(data={CONF_WEBHOOK_ID: "e" * 64}).add_to_hass(hass)
    entry = make_entry(data={"address": "", "token": ""}, unique_id=None)
    entry.add_to_hass(hass)
    result = await _reconfigure(hass, entry, address=BRIDGE, token=TOKEN)
    assert result["reason"] == "already_configured"


async def test_reconfigure_web_only_entry_new_web_token(hass, fake):
    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    done = await _reconfigure(hass, entry, address="", web_token="new-web")
    assert done["reason"] == "reconfigure_successful"
    assert entry.unique_id is None
    assert entry.data["web_token"] == "new-web"


def _dhcp(ip="192.168.1.51", hostname=f"nuki_bridge_{HARDWARE_ID:x}"):
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

    return DhcpServiceInfo(ip=ip, hostname=hostname, macaddress="54d272aabbcc")


async def _discover(hass, info=None):
    from homeassistant.config_entries import SOURCE_DHCP

    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_DHCP}, data=info or _dhcp())


async def test_dhcp_discovered_bridge_is_set_up(hass, fake, no_setup):
    result = await _discover(hass)
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"address": "192.168.1.51"}
    assert "address" not in [str(marker) for marker in result["data_schema"].schema]
    flows = hass.config_entries.flow.async_progress()
    assert flows[0]["context"]["title_placeholders"] == {"name": f"Nuki Bridge {HARDWARE_ID:X}"}
    assert flows[0]["context"]["unique_id"] == str(HARDWARE_ID)

    error = await hass.config_entries.flow.async_configure(result["flow_id"], {"update_seconds": 30})
    assert error["errors"] == {"base": "no_token"}
    assert error["description_placeholders"] == {"address": "192.168.1.51"}

    done = await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN, "update_seconds": 30})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["data"]["address"] == "192.168.1.51"
    assert done["result"].unique_id == str(HARDWARE_ID)
    assert "192.168.1.51" in fake.bridge_hosts


async def test_manual_setup_while_a_discovery_is_open(hass, fake, no_setup):
    await _discover(hass)
    done = await _submit(hass)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["result"].unique_id == str(HARDWARE_ID)


async def test_dhcp_rejects_other_host_names(hass, fake):
    result = await _discover(hass, _dhcp(hostname="nuki_bridge_xyz"))
    assert result["reason"] == "not_nuki_bridge"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (BRIDGE, "192.168.1.51"),
        (f"{BRIDGE}:8081", "192.168.1.51:8081"),
        ("nuki.local", "nuki.local"),
        ("nuki.local:8080", "nuki.local:8080"),
        ("192.168.1.51", "192.168.1.51"),
    ],
)
async def test_dhcp_updates_the_address_of_a_known_bridge(hass, fake, address, expected):
    entry = make_entry(data={"address": address})
    entry.add_to_hass(hass)
    result = await _discover(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data["address"] == expected


async def test_dhcp_reloads_a_moved_bridge(hass, fake):
    entry = await setup_entry(hass)
    result = await _discover(hass)
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.api.host == "192.168.1.51"


async def test_dhcp_ignores_web_only_entries(hass, fake):
    make_entry(data={"address": "", "token": ""}, unique_id=None).add_to_hass(hass)
    result = await _discover(hass)
    assert result["step_id"] == "discovery_confirm"
