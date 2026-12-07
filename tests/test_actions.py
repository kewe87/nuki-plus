"""Lock actions: verification, safe retries, opening actions, and the check-up."""

import asyncio
import types

import pytest
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.nuki_ng import nuki
from custom_components.nuki_ng.constants import DOMAIN, EVENT_ACTION
from custom_components.nuki_ng.nuki import NukiActionFailed, NukiError

from .conftest import LOCK_ID, OPENER_ID, WEB_LOCK_ID, Reply, connect_error, setup_entry

FAILED = {"success": False}


def fast_sleep(monkeypatch, longest):
    """Shorten the pauses of the client only (not of Home Assistant)."""
    fast = types.SimpleNamespace(**{k: getattr(asyncio, k) for k in dir(asyncio) if not k.startswith("__")})
    fast.sleep = lambda seconds: asyncio.sleep(min(seconds, longest))
    monkeypatch.setattr(nuki, "asyncio", fast)


def actions(fake):
    return [(int(q["nukiId"]), int(q["action"]), int(q["deviceType"])) for _, _, q, _ in fake.requests("/lockAction")]


async def test_action_is_confirmed_by_the_bridge(hass, fake, entry):
    coordinator = entry.runtime_data
    events = async_capture_events(hass, EVENT_ACTION)
    result = await coordinator.action(LOCK_ID, "unlock")
    assert (result.success, result.attempts, result.outcome, result.verified, result.confirmed_by) == (
        True, 1, "success", True, "bridge")
    assert actions(fake) == [(LOCK_ID, 1, 4)]
    await hass.async_block_till_done()
    assert events[0].data["action"] == "unlock" and events[0].data["success"] is True
    assert coordinator.stats_for(LOCK_ID).total == 1
    assert coordinator.last_action_error is None
    # the state is polled right after the action
    assert coordinator.data["devices"][LOCK_ID]["lastKnownState"]["stateName"] == "unlocked"


async def test_reported_failure_is_retried(hass, fake, entry):
    coordinator = entry.runtime_data
    fake.queue("/lockAction", FAILED)
    result = await coordinator.action(LOCK_ID, "lock_n_go")
    assert result.attempts == 2
    assert result.confirmed_by == "bridge"
    assert coordinator.failed_actions == 1
    assert coordinator.stats_for(LOCK_ID).retried == 1


async def test_failure_but_target_state_reached(hass, fake, entry):
    coordinator = entry.runtime_data
    fake.set_state(LOCK_ID, 3, "unlocked", "2026-12-07T11:00:00+00:00")
    fake.queue("/lockAction", Reply(json=FAILED))
    result = await coordinator.action(LOCK_ID, "unlock")
    assert result.attempts == 1
    assert result.confirmed_by == "state"
    assert len(actions(fake)) == 1


async def test_unreachable_bridge_is_waited_for(hass, fake, entry):
    coordinator = entry.runtime_data
    fake.queue("/lockAction", connect_error())
    result = await coordinator.action(LOCK_ID, "unlock")
    assert result.attempts == 2
    # the bridge was asked for /info before the second attempt
    paths = [c[1] for c in fake.calls]
    first = paths.index("/lockAction")
    assert "/info" in paths[first:paths.index("/lockAction", first + 1)]


async def test_waiting_for_a_rebooting_bridge(hass, fake, entry, monkeypatch):
    coordinator = entry.runtime_data
    fast_sleep(monkeypatch, 0)
    fake.queue("/lockAction", TimeoutError())
    fake.queue("/info", connect_error(), connect_error())
    result = await coordinator.action(LOCK_ID, "unlock")
    assert result.attempts == 2
    assert result.confirmed_by == "bridge"


async def test_bridge_that_does_not_come_back(hass, fake, entry, monkeypatch):
    coordinator = entry.runtime_data
    monkeypatch.setattr(nuki, "ACTION_DEADLINE", 0.3)
    fast_sleep(monkeypatch, 0.01)
    fake.queue("/lockAction", connect_error())
    fake.queue("/info", *[connect_error()] * 200)
    with pytest.raises(NukiActionFailed) as err:
        await coordinator.action(LOCK_ID, "unlock")
    assert err.value.outcome == "not_executed"
    assert err.value.attempts == 1
    fake.queued.clear()


async def test_retries_run_out(hass, fake):
    entry = await setup_entry(hass, options={"action_retries": 1})
    coordinator = entry.runtime_data
    fake.queue("/lockAction", FAILED, FAILED)
    events = async_capture_events(hass, EVENT_ACTION)
    with pytest.raises(NukiActionFailed) as err:
        await coordinator.action(LOCK_ID, "unlock")
    assert err.value.outcome == "not_executed"
    assert err.value.attempts == 2
    assert coordinator.failed_actions == 2
    assert coordinator.last_action_error.startswith("unlock: Bridge reported failure")
    await hass.async_block_till_done()
    assert events[-1].data["success"] is False
    assert hass.states.get("sensor.nuki_bridge_failed_actions").state == "2"
    assert hass.states.get("sensor.nuki_bridge_failed_actions").attributes["last_error"].startswith("unlock:")


async def test_timeout_makes_the_outcome_unknown(hass, fake):
    entry = await setup_entry(hass, options={"action_retries": 0})
    fake.queue("/lockAction", TimeoutError())
    with pytest.raises(NukiActionFailed) as err:
        await entry.runtime_data.action(LOCK_ID, "lock")
    assert err.value.outcome == "unknown"


async def test_opening_is_never_repeated_after_a_timeout(hass, fake, entry, caplog):
    coordinator = entry.runtime_data
    fake.queue("/lockAction", TimeoutError())
    with pytest.raises(NukiActionFailed) as err:
        await coordinator.action(LOCK_ID, "open")
    assert err.value.outcome == "unknown"
    assert len(actions(fake)) == 1
    assert "not repeating 'open'" in caplog.text


async def test_opening_confirmed_by_a_push_during_the_request(hass, fake, entry):
    coordinator = entry.runtime_data

    def door_opens_but_answer_is_lost(query):
        coordinator._apply_callback({"nukiId": LOCK_ID, "deviceType": 4, "state": 7})
        raise TimeoutError()

    fake.queue("/lockAction", door_opens_but_answer_is_lost)
    result = await coordinator.action(LOCK_ID, "open")
    assert result.confirmed_by == "push"
    assert result.attempts == 1


async def test_opening_confirmed_by_a_push_while_waiting(hass, fake, entry):
    coordinator = entry.runtime_data

    def door_opened(query):
        coordinator._apply_callback({"nukiId": OPENER_ID, "deviceType": 2, "state": 5})
        return Reply(json=[])

    fake.queue("/lockAction", FAILED)
    fake.queue("/list", door_opened)
    result = await coordinator.action(OPENER_ID, "electric_strike_actuation")
    assert result.confirmed_by == "push"
    assert len(actions(fake)) == 1


async def test_reported_open_failure_is_retried(hass, fake, entry):
    coordinator = entry.runtime_data
    fake.queue("/lockAction", FAILED)
    fake.queue("/list", Reply(500, text="err"))
    result = await coordinator.action(LOCK_ID, "open")
    assert result.attempts == 2
    assert actions(fake) == [(LOCK_ID, 3, 4), (LOCK_ID, 3, 4)]


async def test_no_retry_after_the_deadline(hass, fake, entry, monkeypatch):
    monkeypatch.setattr(nuki, "ACTION_DEADLINE", 0)
    fake.queue("/lockAction", FAILED)
    with pytest.raises(NukiActionFailed):
        await entry.runtime_data.action(LOCK_ID, "lock")
    assert len(actions(fake)) == 1


async def test_deadline_passes_while_waiting(hass, fake, entry, monkeypatch):
    coordinator = entry.runtime_data
    monkeypatch.setattr(nuki, "ACTION_DEADLINE", 0.2)

    async def slow_wait(deadline):
        await asyncio.sleep(0.25)

    monkeypatch.setattr(coordinator, "_wait_for_bridge", slow_wait)
    fake.queue("/lockAction", connect_error())
    with pytest.raises(NukiActionFailed):
        await coordinator.action(LOCK_ID, "lock")
    assert len(actions(fake)) == 1


async def test_no_retry_while_unloading(hass, fake, entry):
    coordinator = entry.runtime_data

    def unloading(query):
        coordinator._closing = True
        return Reply(json=FAILED)

    fake.queue("/lockAction", unloading)
    with pytest.raises(NukiActionFailed):
        await coordinator.action(LOCK_ID, "lock")
    assert len(actions(fake)) == 1
    coordinator._closing = False


async def test_rejected_token_during_action_starts_reauth(hass, fake, entry):
    fake.auth_modes = set()
    with pytest.raises(NukiActionFailed) as err:
        await entry.runtime_data.action(LOCK_ID, "lock")
    assert err.value.outcome == "not_executed"
    await hass.async_block_till_done()
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == ["reauth"]


async def test_web_only_action(hass, fake):
    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    coordinator = entry.runtime_data
    result = await coordinator.action(WEB_LOCK_ID, "unlock")
    assert (result.verified, result.confirmed_by) == (False, "web")
    posts = fake.requests(f"/smartlock/{WEB_LOCK_ID}/action", "POST")
    assert posts[0][3] == {"action": 1}
    with pytest.raises(HomeAssistantError, match="Not supported without bridge"):
        await coordinator.do_reboot()
    with pytest.raises(HomeAssistantError, match="Not supported without bridge"):
        await coordinator.do_fwupdate()
    with pytest.raises(HomeAssistantError, match="Not supported without bridge"):
        await coordinator.do_delete_callback("http://x")


async def test_invalid_actions(hass, fake, entry):
    coordinator = entry.runtime_data
    with pytest.raises(NukiError, match="Unknown action"):
        await coordinator.action(LOCK_ID, "explode")
    coordinator.api.token = None
    coordinator.api.web_token = None
    with pytest.raises(NukiError, match="Neither bridge nor web API"):
        await coordinator.action(LOCK_ID, "lock")


async def test_target_states_of_the_opener(hass, fake, entry):
    coordinator = entry.runtime_data
    reached = coordinator._target_reached
    assert reached(OPENER_ID, "activate_rto", {"state": 3})
    assert reached(OPENER_ID, "lock", {"state": 1, "mode": 2})
    assert not reached(OPENER_ID, "lock", {"state": 1, "mode": 3})
    assert reached(OPENER_ID, "activate_continuous_mode", {"mode": 3})
    assert not reached(OPENER_ID, "electric_strike_actuation", {"state": 5})
    assert reached(LOCK_ID, "lock", {"state": 1})
    assert not reached(LOCK_ID, "open", {"state": 5})


# ---- check-up ------------------------------------------------------------


async def test_checkup_report_and_notification(hass, fake, entry):
    coordinator = entry.runtime_data
    report = await coordinator.async_checkup(notify=True)
    await hass.async_block_till_done()
    ids = {c["id"]: c["status"] for c in report["checks"]}
    assert ids["bridge"] == "ok"
    assert ids["clock"] == "ok"
    assert ids["auth"] == "ok"
    assert ids["web"] == "ok"
    assert report["status"] == "ok"
    shown = persistent_notification._async_get_or_create_notifications(hass)
    note = shown[f"{DOMAIN}_checkup_{entry.entry_id}"]
    assert note["title"] == "Nuki check-up"
    assert "✅" in note["message"]
    assert hass.states.get("sensor.nuki_bridge_health").attributes["last_checkup_status"] == "ok"


async def test_checkup_finds_problems(hass, fake, entry):
    coordinator = entry.runtime_data
    hass.config.language = "de"
    fake.devices[LOCK_ID]["lastKnownState"]["batteryCritical"] = True
    await coordinator.async_refresh()
    fake.queue("/info", connect_error())
    fake.queue("/smartlock", Reply(500, text="err"))
    report = await coordinator.async_checkup()
    ids = {c["id"]: c for c in report["checks"]}
    assert ids["bridge"]["status"] == "problem"
    assert ids["web"]["status"] == "problem"
    assert "clock" not in ids
    assert report["status"] == "problem"
    battery = [c for c in report["checks"] if c["id"] == "battery" and c["device"] == "Haustür"]
    assert battery[0]["status"] == "problem"
    assert coordinator.last_checkup is report


async def test_unstable_bridge_issue_goes_away(hass, fake, entry):
    coordinator = entry.runtime_data
    issue_id = f"bridge_unstable_{entry.entry_id}"
    ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                          translation_key="bridge_unstable", translation_placeholders={"problems": "x"})
    coordinator._update_repair()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
