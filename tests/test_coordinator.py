"""Polling, push updates, outages and the bridge callback housekeeping."""

import logging
from datetime import timedelta
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.nuki_ng import nuki
from custom_components.nuki_ng.constants import DOMAIN, EVENT_PROBLEM
from custom_components.nuki_ng.nuki import (
    NukiError,
    NukiInterface,
    parse_bridge_address,
    redact,
)

from .conftest import (
    BRIDGE,
    HOOK_ID,
    LOCK_ID,
    OPENER_ID,
    WEB_LOCK_ID,
    WEB_OPENER_ID,
    WEB_TOKEN,
    Reply,
    connect_error,
    entity_id,
    make_entry,
    setup_entry,
)

HOOK = f"/api/webhook/{HOOK_ID}"


def lock_state(hass):
    return hass.states.get(entity_id(hass, "lock", f"nuki-{LOCK_ID}-lock"))


# ---- helpers of the client ---------------------------------------------------


def test_bridge_address_parsing():
    assert parse_bridge_address("http://10.0.0.2:8081/") == ("10.0.0.2", 8081)
    assert parse_bridge_address("nuki.local") == ("nuki.local", 8080)
    assert parse_bridge_address("[fe80::1]") == ("[fe80::1]", 8080)
    assert parse_bridge_address(None) == ("", 8080)


def test_secrets_are_redacted():
    assert redact("http://b/list?token=abc&ts=1&rnr=2&hash=x") == "http://b/list?token=***&ts=***&rnr=***&hash=***"
    assert redact("ctoken=aa&nonce=bb") == "ctoken=***&nonce=***"


# ---- polling -------------------------------------------------------------------


async def test_poll_combines_bridge_and_web_data(hass, fake, entry):
    data = entry.runtime_data.data
    lock = data["devices"][LOCK_ID]
    assert lock["webId"] == WEB_LOCK_ID
    assert set(lock["web_auth"]) == {"auth1", "auth2"}
    # the first log entry with a known action counts; unlatch is the last unlock
    assert lock["last_log"] == {"name": "Kevin", "timestamp": "2026-12-07T09:30:00.000+00:00", "action": "lock"}
    assert lock["last_unlock_log"]["name"] == "Anna"
    assert lock["last_unlock_log"]["action"] == "unlatch"
    assert lock["advancedConfig"] == {"autoLock": False, "lngTimeout": 20}
    assert lock["bridge_info"]["rssi"] == -60
    opener = data["devices"][OPENER_ID]
    assert opener["webId"] == WEB_OPENER_ID
    assert opener["last_log"]["action"] == "electric_strike_actuation"
    assert opener["last_unlock_log"] == {}
    assert opener["openerAdvancedConfig"]["doorbellSuppression"] == 4
    info = data["bridge_info"]
    assert info["callback_reachable"] is True
    assert info["auth_mode"] == "encrypted"
    assert info["callback_url"].endswith(HOOK)


async def test_web_failures_keep_the_previous_web_data(hass, fake, entry, caplog):
    coordinator = entry.runtime_data
    fake.queue(f"/smartlock/{WEB_LOCK_ID}/auth", Reply(500, text="err"))
    fake.queue(f"/smartlock/{WEB_LOCK_ID}/log", Reply(500, text="err"))
    fake.queue("/smartlock", Reply(502, text="bad gateway"))
    await coordinator.async_refresh()
    lock = coordinator.data["devices"][LOCK_ID]
    assert set(lock["web_auth"]) == {"auth1", "auth2"}
    assert lock["last_log"]["name"] == "Kevin"
    assert "Web API request has failed" in caplog.text
    assert coordinator.last_update_success


async def test_web_only_entry(hass, fake):
    # an entry without a usable smartlock id is skipped
    fake.web.append({"type": 4, "name": "Broken", "smartlockId": None})
    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    coordinator = entry.runtime_data
    assert set(coordinator.data["devices"]) == {WEB_LOCK_ID, WEB_OPENER_ID}
    lock = coordinator.data["devices"][WEB_LOCK_ID]
    assert lock["webId"] == WEB_LOCK_ID
    assert lock["lastKnownState"]["stateName"] == "locked"
    assert lock["lastKnownState"]["doorsensorStateName"] == "door closed"
    assert lock["firmwareVersion"] == "263425"
    assert coordinator.data["bridge_info"] is None
    assert not fake.requests("/info")
    assert hass.states.get(entity_id(hass, "lock", f"nuki-{WEB_LOCK_ID}-lock")).state == "locked"
    # no bridge, no bridge entities except the check-up
    assert hass.states.get("binary_sensor.nuki_bridge_connected") is None


async def test_no_device_data_fails(hass, fake):
    fake.devices = {}
    fake.web = []
    entry = await setup_entry(hass)
    assert entry.state.name == "SETUP_RETRY"


async def test_outage_keeps_state_then_turns_unavailable_and_recovers(hass, fake, entry, caplog):
    coordinator = entry.runtime_data
    for _ in range(2):
        fake.queue("/info", connect_error())
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert lock_state(hass).state == "locked"
    assert coordinator.update_interval == timedelta(seconds=20)
    assert "keeping last known state" in caplog.text

    fake.queue("/info", TimeoutError())
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert lock_state(hass).state == STATE_UNAVAILABLE

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert lock_state(hass).state == "locked"
    assert coordinator.update_interval == timedelta(seconds=30)
    assert "Update succeeded again after 3 failure(s)" in caplog.text


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (Reply(text="<html>"), "Invalid JSON"),
        (Reply(500, text="token=abc boom"), "HTTP 500"),
        ({"not": "a list"}, "Unexpected /list response"),
        (aiohttp.ServerDisconnectedError(), "Connection error"),
        (Reply(503), "HTTP 503"),
    ],
)
async def test_bad_bridge_answers_fail_the_update(hass, fake, entry, reply, message):
    coordinator = entry.runtime_data
    coordinator._poll_failures = nuki.MAX_POLL_FAILURES
    # 503 means busy: it is retried, so it has to come four times
    fake.queue("/list", *([reply] * (nuki.BRIDGE_BUSY_RETRIES + 1 if isinstance(reply, Reply) and reply.status == 503 else 1)))
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert message in str(coordinator.last_exception)
    assert "abc" not in str(coordinator.last_exception)


async def test_busy_bridge_is_retried(hass, fake, entry):
    coordinator = entry.runtime_data
    before = len(fake.requests("/list"))
    fake.queue("/list", Reply(503), Reply(503))
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert len(fake.requests("/list")) - before == 3


async def test_unexpected_info_answer(hass, fake, entry):
    coordinator = entry.runtime_data
    coordinator._poll_failures = nuki.MAX_POLL_FAILURES
    fake.queue("/info", ["not", "a", "dict"])
    await coordinator.async_refresh()
    assert "Unexpected /info response" in str(coordinator.last_exception)


async def test_rejected_token_while_polling_starts_reauth(hass, fake, entry):
    fake.auth_modes = set()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_bridge_restart_is_tracked(hass, fake, entry, caplog):
    coordinator = entry.runtime_data
    first = coordinator.bridge_last_restart
    assert abs((first - fake.boot).total_seconds()) <= 1
    await coordinator.async_refresh()
    assert coordinator.bridge_last_restart == first
    fake.boot = dt_util.utcnow().replace(microsecond=0) - timedelta(seconds=30)
    with caplog.at_level(logging.INFO):
        await coordinator.async_refresh()
    assert "Nuki bridge has restarted" in caplog.text
    assert coordinator.bridge_last_restart != first
    # incomplete data is ignored
    coordinator._track_bridge_restart({"uptime": "x"})
    assert coordinator.bridge_last_restart is not None


async def test_polled_state_without_new_timestamp_does_not_undo_a_push(hass, fake, entry, hass_client_no_auth):
    coordinator = entry.runtime_data
    coordinator._bridge_ips = {"127.0.0.1"}
    client = await hass_client_no_auth()
    resp = await client.post(HOOK, json={"nukiId": LOCK_ID, "deviceType": 4, "state": 3, "stateName": "unlocked"})
    assert resp.status == 200
    assert lock_state(hass).state == "unlocked"
    # The bridge still reports its old state with the old timestamp
    await coordinator.async_refresh()
    assert lock_state(hass).state == "unlocked"
    # A newer polled state wins again
    fake.set_state(LOCK_ID, 1, "locked", "2026-12-07T11:00:00+00:00")
    await coordinator.async_refresh()
    assert lock_state(hass).state == "locked"


async def test_device_without_state_keeps_the_previous_one(hass, fake, entry):
    coordinator = entry.runtime_data
    del fake.devices[LOCK_ID]["lastKnownState"]
    await coordinator.async_refresh()
    assert coordinator.data["devices"][LOCK_ID]["lastKnownState"]["stateName"] == "locked"


# ---- push via the webhook --------------------------------------------------


@pytest.fixture
async def client(hass, entry, hass_client_no_auth):
    entry.runtime_data._bridge_ips = {"127.0.0.1"}
    return await hass_client_no_auth()


async def test_push_updates_the_state(hass, fake, entry, client):
    coordinator = entry.runtime_data
    resp = await client.post(HOOK, json={
        "nukiId": LOCK_ID, "deviceType": 4, "state": 5, "stateName": "unlatched",
        "batteryChargeState": 150, "batteryCritical": 1, "doorsensorState": True,
        "stateNameX": "ignored", "doorsensorStateName": "x" * 65,
    })
    assert resp.status == 200
    assert lock_state(hass).state == "open"
    state = coordinator.data["devices"][LOCK_ID]["lastKnownState"]
    # invalid values are dropped, the rest stays
    assert state["batteryChargeState"] == 80
    assert state["batteryCritical"] is False
    assert state["doorsensorState"] == 2
    assert state["doorsensorStateName"] == "door closed"
    assert coordinator.last_push is not None
    assert coordinator.rejected_pushes == 0


async def test_head_request_answers_without_change(hass, fake, entry, client):
    resp = await client.head(HOOK)
    assert resp.status == 200


async def test_push_from_other_host_is_rejected(hass, fake, entry, client):
    coordinator = entry.runtime_data
    coordinator._bridge_ips = {BRIDGE}
    resp = await client.post(HOOK, json={"nukiId": LOCK_ID, "deviceType": 4, "state": 3})
    assert resp.status == 403
    assert coordinator.rejected_pushes == 1
    assert lock_state(hass).state == "locked"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("{broken", 400),
        ("[1, 2]", 400),
        ('{"pad": "' + "x" * 5000 + '"}', 413),
    ],
)
async def test_bad_push_bodies(hass, fake, entry, client, body, status):
    resp = await client.post(HOOK, data=body, headers={"Content-Type": "application/json"})
    assert resp.status == status
    assert entry.runtime_data.rejected_pushes == 1


async def test_pushes_for_unknown_or_wrong_devices_are_ignored(hass, fake, entry, client):
    coordinator = entry.runtime_data
    for body in (
        {"nukiId": 1, "deviceType": 4, "state": 3},
        {"nukiId": True, "deviceType": 4, "state": 3},
        {"nukiId": LOCK_ID, "deviceType": 4, "unknownField": 1},
    ):
        assert (await client.post(HOOK, json=body)).status == 200
    assert coordinator.rejected_pushes == 0
    assert (await client.post(HOOK, json={"nukiId": LOCK_ID, "deviceType": 2, "state": 3})).status == 200
    assert coordinator.rejected_pushes == 1
    assert coordinator.last_push is None
    assert lock_state(hass).state == "locked"


async def test_ring_fires_event_once_and_resets(hass, fake, entry, client):
    ring = entity_id(hass, "binary_sensor", f"nuki-{OPENER_ID}-ring_action")
    event = entity_id(hass, "event", f"nuki-{OPENER_ID}-doorbell")
    body = {"nukiId": OPENER_ID, "deviceType": 2, "ringactionState": True,
            "ringactionTimestamp": "2026-12-07T12:00:00+00:00"}
    await client.post(HOOK, json=body)
    await hass.async_block_till_done()
    assert hass.states.get(ring).state == "on"
    fired = hass.states.get(event)
    assert fired.attributes["event_type"] == "ring"
    assert fired.attributes["timestamp"] == "2026-12-07T12:00:00+00:00"
    # the same ring sent twice is one ring
    await client.post(HOOK, json=body)
    await hass.async_block_till_done()
    assert hass.states.get(event).state == fired.state
    # invalid timestamps are not taken
    await client.post(HOOK, json={**body, "ringactionTimestamp": "yesterday"})
    await hass.async_block_till_done()
    assert hass.states.get(ring).attributes["timestamp"] == "2026-12-07T12:00:00+00:00"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert hass.states.get(ring).state == "off"


async def test_bridge_with_hostname_is_resolved_again(hass, fake, hass_client_no_auth):
    async def resolve(host, port, **kwargs):
        assert host == "nuki.local"
        return [(2, 1, 6, "", (resolve.ip, 0))]

    resolve.ip = "192.168.1.77"
    with patch.object(hass.loop, "getaddrinfo", resolve):
        entry = await setup_entry(hass, data={"address": "nuki.local"})
        coordinator = entry.runtime_data
        assert coordinator._bridge_ips == {"192.168.1.77"}
        client = await hass_client_no_auth()
        body = {"nukiId": LOCK_ID, "deviceType": 4, "state": 3}
        assert fake.bridge_hosts == {"nuki.local"}
        assert (await client.post(HOOK, json=body)).status == 403
        # the bridge got a new address by DHCP
        resolve.ip = "127.0.0.1"
        coordinator._ips_resolved -= 120
        assert (await client.post(HOOK, json=body)).status == 200
    assert lock_state(hass).state == "unlocked"


async def test_unresolvable_bridge_name(hass, fake, caplog):
    async def fail(*args, **kwargs):
        raise OSError("no such host")

    with patch.object(hass.loop, "getaddrinfo", fail):
        await setup_entry(hass, data={"address": "nuki.local"})
    assert "Cannot resolve bridge address nuki.local" in caplog.text


# ---- bridge callback housekeeping ---------------------------------------


async def test_stale_own_callbacks_are_replaced_and_foreign_kept(hass, fake):
    entry = make_entry()
    fake.callbacks = [
        {"id": 7, "url": "http://other-system/cb"},
        {"id": 8, "url": f"http://old:8123/api/webhook/nuki_ng_bridge_hook_{entry.entry_id}"},
    ]
    await setup_entry(hass, entry)
    urls = [c["url"] for c in fake.callbacks]
    assert urls == ["http://other-system/cb", f"http://192.168.1.10:8123{HOOK}"]
    callback_set = hass.states.get("binary_sensor.nuki_bridge_callback_set")
    assert callback_set.state == "on"
    assert callback_set.attributes == {**callback_set.attributes, "callbacks_registered": 2, "foreign_callbacks": 1}


async def test_full_callback_slots_raise_a_repair_issue(hass, fake):
    fake.callbacks = [{"id": i, "url": f"http://other/{i}"} for i in range(3)]
    entry = await setup_entry(hass)
    issue_id = f"callback_slots_full_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert hass.states.get("binary_sensor.nuki_bridge_callback_set").state == "off"
    fake.callbacks.pop()
    await entry.runtime_data.async_refresh()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert hass.states.get("binary_sensor.nuki_bridge_callback_set").state == "on"


async def test_failed_callback_registration_is_only_logged(hass, fake, caplog):
    fake.queue("/callback/add", {"success": False, "message": "nope"})
    entry = await setup_entry(hass)
    assert entry.state.name == "LOADED"
    assert "Adding callback failed: nope" in caplog.text
    assert entry.runtime_data.data["bridge_info"]["callbacks_list"] is None


async def test_failed_callback_removal_is_reported(hass, fake):
    entry = make_entry()
    fake.callbacks = [{"id": 8, "url": f"http://old:8123/api/webhook/nuki_ng_bridge_hook_{entry.entry_id}"}]
    fake.queue("/callback/remove", {"success": False, "message": "locked"})
    await setup_entry(hass, entry)
    assert entry.runtime_data.data["bridge_info"]["callbacks_list"] is None


async def test_unreachable_url_falls_back_to_detected_url(hass, fake, caplog):
    fake.probe["192.168.1.10"] = 404
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    assert coordinator.hass_url == "http://10.10.10.10:8123"
    assert coordinator.callback_reachable is True
    assert "is not reachable, using http://10.10.10.10:8123 instead" in caplog.text
    assert fake.callbacks[0]["url"] == f"http://10.10.10.10:8123{HOOK}"


async def test_no_reachable_url_raises_a_repair_issue(hass, fake):
    fake.probe["192.168.1.10"] = 404
    fake.probe["10.10.10.10"] = aiohttp.ClientError("refused")
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    issue_id = f"callback_unreachable_{entry.entry_id}"
    assert coordinator.callback_reachable is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert hass.states.get("binary_sensor.nuki_bridge_callback_reachable").state == "off"
    # unreachable URLs are checked again on every poll, and the issue goes away once it works
    fake.probe.clear()
    await coordinator.async_refresh()
    assert coordinator.callback_reachable is True
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # a reachable URL is not probed on every poll
    probes = len(fake.requests(HOOK, "HEAD"))
    await coordinator.async_refresh()
    assert len(fake.requests(HOOK, "HEAD")) == probes


async def test_without_any_url_no_callback_is_registered(hass, fake):
    with patch("custom_components.nuki_ng.nuki.get_url", side_effect=nuki.NoURLAvailableError):
        entry = await setup_entry(hass, options={"hass_url": ""})
    coordinator = entry.runtime_data
    assert coordinator.hass_url == ""
    assert fake.callbacks == []
    assert coordinator.data["bridge_info"]["callback_url"] is None
    await hass.config_entries.async_unload(entry.entry_id)
    assert not fake.requests("/callback/remove")


# ---- bridge log ---------------------------------------------------------


def _log(seconds_ago, type_, dev=None):
    ts = (dt_util.utcnow() - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    item = {"timestamp": ts, "type": type_}
    if dev:
        item["nukiId"] = f"{dev:X}"
    return item


async def test_bridge_log_problems_are_reported(hass, fake, caplog):
    fake.log = [
        _log(10, "BLE-EarlyDisconnect", LOCK_ID),
        _log(20, "UartCRCError"),
        _log(30, "BLE-RebootBLEFailed"),
        _log(40, "System-Startup"),
        _log(50, "HTTP-Request"),
    ]
    events = async_capture_events(hass, EVENT_PROBLEM)
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    kinds = {e.data["kind"]: e.data for e in events}
    assert set(kinds) == {"ble_drop", "uart", "ble_failure", "restart"}
    assert kinds["ble_drop"]["device"] == "Haustür"
    assert kinds["uart"]["device"] == "Nuki Bridge"
    assert "Haustür: 1 Bluetooth connection drop(s)" in caplog.text
    assert coordinator.ble_drops(LOCK_ID) == 1
    # the bridge gave up on Bluetooth: repair issue
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"bridge_unstable_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders["problems"] == (
        "Bridge: restarts: Gave up on Bluetooth 1 time(s) in the last 24 h and restarted."
    )
    assert hass.states.get("sensor.nuki_bridge_health").state == "problem"
    assert hass.states.get("sensor.nuki_bridge_data_errors_24h").state == "1"
    assert hass.states.get(entity_id(hass, "sensor", f"nuki-{LOCK_ID}-ble_drops")).state == "1"


async def test_repairs_can_be_switched_off(hass, fake):
    fake.log = [_log(30, "BLE-RebootBLEFailed")]
    entry = await setup_entry(hass, options={"health_repairs": False, "logbook_entries": False})
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"bridge_unstable_{entry.entry_id}") is None


async def test_bridge_log_is_read_rarely_and_failures_are_harmless(hass, fake, caplog):
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    assert len(fake.requests("/log")) == 1
    await coordinator.async_refresh()
    assert len(fake.requests("/log")) == 1
    coordinator._log_read -= nuki.LOG_READ_SECONDS
    fake.queue("/log", {"no": "list"})
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    coordinator._log_read -= nuki.LOG_READ_SECONDS
    with patch.object(coordinator.bridge_log, "feed", side_effect=RuntimeError("bug")):
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert "Evaluating the bridge log failed" in caplog.text


async def test_bridge_log_gap_is_noticed(hass, fake, entry):
    coordinator = entry.runtime_data
    coordinator.bridge_log.last_time = dt_util.utcnow().timestamp() - 3600
    fake.log = [_log(i, "HTTP-Request") for i in range(nuki.LOG_READ_COUNT)]
    await coordinator._read_bridge_log()
    assert coordinator.bridge_log.gap is True


async def test_log_watching_can_be_switched_off(hass, fake):
    entry = await setup_entry(hass, options={"watch_bridge_log": False})
    assert not fake.requests("/log")
    assert hass.states.get("sensor.nuki_bridge_data_errors_24h") is None
    assert entry.runtime_data.watch_log is False


async def test_health_is_kept_across_restarts(hass, fake, hass_storage):
    entry = make_entry()
    hass_storage[f"{DOMAIN}.{entry.entry_id}.health"] = {
        "version": 1,
        "key": f"{DOMAIN}.{entry.entry_id}.health",
        "data": {"failed_actions": 4, "last_checkup": {"status": "ok"}, "actions": {
            str(LOCK_ID): {"last": {"action": "lock", "success": True, "attempts": 1, "seconds": 2.5,
                                    "confirmed_by": "bridge", "at": dt_util.utcnow().timestamp()},
                           "total": 1, "failed": 0, "retried": 0, "recent": []}}},
    }
    await setup_entry(hass, entry)
    assert hass.states.get("sensor.nuki_bridge_failed_actions").state == "4"
    assert hass.states.get(entity_id(hass, "sensor", f"nuki-{LOCK_ID}-last_action")).state == "2.5"


# ---- firmware release notes ---------------------------------------------


async def test_firmware_release_notes(hass, fake, entry):
    coordinator = entry.runtime_data
    assert [r.version for r in coordinator.firmware_releases] == ["4.3.0"]
    req = fake.requests("/api/v2/help_center/articles/search.json")
    assert req[0][2]["query"] == "Release Notes"
    # not asked again until due
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(fake.requests("/api/v2/help_center/articles/search.json")) == 1


async def test_firmware_pages_and_failures(hass, fake):
    fake.queue("/api/v2/help_center/articles/search.json",
               {"results": [], "next_page": "2"}, {"results": [], "next_page": None})
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    assert len(fake.requests("/api/v2/help_center/articles/search.json")) == 2
    assert coordinator.firmware_releases == []
    fake.queue("/api/v2/help_center/articles/search.json", Reply(500, text="err"))
    await coordinator._load_firmware_releases()
    assert coordinator.firmware_releases == []
    await coordinator._load_firmware_releases()
    assert [r.version for r in coordinator.firmware_releases] == ["4.3.0"]


async def test_firmware_check_can_be_switched_off(hass, fake):
    await setup_entry(hass, options={"firmware_check": False})
    assert not fake.requests("/api/v2/help_center/articles/search.json")
    assert hass.states.get("update.nuki_haustur_firmware") is None


# ---- client details -----------------------------------------------------


async def test_web_update_config_checks_the_section(hass, fake):
    api = NukiInterface(hass, web_token=WEB_TOKEN)
    with pytest.raises(NukiError, match="Unknown config section"):
        await api.web_update_config(WEB_LOCK_ID, "bogus", {})
    with pytest.raises(NukiError, match="not available"):
        await api.web_update_config(WEB_LOCK_ID, "openerAdvancedConfig", {})
    fake.auths[WEB_LOCK_ID] = {"not": "a list"}
    assert await api.web_list_all_auths(WEB_LOCK_ID) == {}
    fake.web_logs[WEB_LOCK_ID] = {"not": "a list"}
    assert await api.web_get_logs(WEB_LOCK_ID) == ({}, {})
    with pytest.raises(NukiError, match="Unknown action"):
        await api.web_lock_action(WEB_LOCK_ID, "explode")
    with pytest.raises(NukiError, match="Unknown action"):
        await NukiInterface(hass, bridge=BRIDGE, token="t").bridge_lock_action(LOCK_ID, "explode", 4)


async def test_removing_unknown_callback(hass, fake):
    api = NukiInterface(hass, bridge=BRIDGE, token="bridge-secret")
    assert await api.bridge_remove_callback("http://nowhere") is False


async def test_pending_ring_reset_is_cancelled_on_unload(hass, fake, entry, client):
    coordinator = entry.runtime_data
    await client.post(HOOK, json={"nukiId": OPENER_ID, "deviceType": 2, "ringactionState": True})
    assert coordinator._ring_reset
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert coordinator._ring_reset == {}


async def test_ring_timestamp_survives_a_poll_without_it(hass, fake, entry):
    coordinator = entry.runtime_data
    del fake.devices[OPENER_ID]["lastKnownState"]["ringactionTimestamp"]
    await coordinator.async_refresh()
    state = coordinator.data["devices"][OPENER_ID]["lastKnownState"]
    assert state["ringactionTimestamp"] == "2026-12-07T09:00:00+00:00"


async def test_rejected_token_on_callback_check_starts_reauth(hass, fake, entry):
    fake.queue("/callback/list", Reply(401, text=""))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == ["reauth"]


async def test_bridge_with_fixed_ip_is_not_resolved_again(hass, fake, entry, client):
    coordinator = entry.runtime_data
    coordinator._bridge_ips = {BRIDGE}
    coordinator._ips_resolved -= 120
    resp = await client.post(HOOK, json={"nukiId": LOCK_ID, "deviceType": 4, "state": 3})
    assert resp.status == 403
    assert coordinator._bridge_ips == {BRIDGE}


async def test_bridge_log_is_read_at_once_right_after_the_host_booted(hass, fake):
    fake.log = [_log(10, "UartCRCError")]
    import time as real_time
    from unittest.mock import MagicMock

    booted = MagicMock(wraps=real_time)
    booted.monotonic.return_value = 5.0  # the host started five seconds ago
    with patch("custom_components.nuki_ng.nuki.time", booted):
        await setup_entry(hass)
    assert len(fake.requests("/log")) == 1
