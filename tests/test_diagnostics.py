"""Diagnostics download and logbook texts."""

from homeassistant.core import Event

from custom_components.nuki_ng.constants import EVENT_ACTION, EVENT_PROBLEM
from custom_components.nuki_ng.diagnostics import async_get_config_entry_diagnostics
from custom_components.nuki_ng.logbook import async_describe_events

from .conftest import HARDWARE_ID, HOOK_ID, LOCK_ID, TOKEN, WEB_TOKEN


async def test_diagnostics_hide_secrets(hass, fake, entry):
    await entry.runtime_data.action(LOCK_ID, "unlock")
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    for secret in (TOKEN, WEB_TOKEN, HOOK_ID, str(HARDWARE_ID), "192.168.1.10", "Kevin"):
        assert secret not in text
    assert diag["config"]["token"] == "**REDACTED**"
    assert diag["config"]["update_seconds"] == 30
    assert diag["callback"] == {
        "reachable": True, "uses_configured_url": True, "last_push": "None",
        "rejected_pushes": 0, "auth_mode": "encrypted",
    }
    assert diag["health"]["status"] == "ok"
    assert diag["health"]["actions"][str(LOCK_ID)]["total"] == 1
    assert diag["health"]["bridge_log"]["watching"] is True
    assert diag["data"]["bridge_info"]["ids"]["hardwareId"] == "**REDACTED**"
    assert diag["data"]["devices"][LOCK_ID]["lastKnownState"]["stateName"] == "unlocked"


def _describers(hass):
    found = {}
    async_describe_events(hass, lambda domain, event, describe: found.setdefault(event, describe))
    return found


def test_logbook_texts(hass):
    describe = _describers(hass)
    action = describe[EVENT_ACTION]
    assert action(Event(EVENT_ACTION, {"device": "Haustür", "action": "unlock", "success": True,
                                       "seconds": 2.1, "attempts": 1})) == {
        "name": "Nuki Haustür", "message": "unlock: done in 2.1 s"}
    assert action(Event(EVENT_ACTION, {"device": "Haustür", "action": "lock", "success": True,
                                       "seconds": 9, "attempts": 3}))["message"] == "lock: done in 9 s after 3 attempts"
    assert action(Event(EVENT_ACTION, {"device": "Haustür", "action": "open", "success": False, "attempts": 2,
                                       "error": "timeout"}))["message"] == "open: failed after 2 attempt(s): timeout"

    problem = describe[EVENT_PROBLEM]
    assert problem(Event(EVENT_PROBLEM, {"device": "Haustür", "kind": "ble_drop", "count": 3})) == {
        "name": "Nuki Haustür", "message": "3 Bluetooth connection drop(s), the bridge retried"}
    assert problem(Event(EVENT_PROBLEM, {"device": "Nuki Bridge", "kind": "restart"})) == {
        "name": "Nuki Bridge", "message": "the bridge started"}
    assert problem(Event(EVENT_PROBLEM, {"kind": "something_new"})) == {"name": "Nuki Bridge", "message": "something_new"}
