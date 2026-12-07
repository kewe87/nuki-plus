"""The actions of the integration: execute_action, check-up and bridge maintenance."""

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.nuki_ng.constants import DOMAIN

from .conftest import (
    HARDWARE_ID,
    LOCK_ID,
    OPENER_ID,
    entity_id,
    make_entry,
    setup_entry,
)


def device_id(hass, entry, ident):
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, ident) in device.identifiers:
            return device.id
    raise AssertionError(ident)


def actions(fake):
    return [(int(q["nukiId"]), int(q["action"])) for _, _, q, _ in fake.requests("/lockAction")]


async def call(hass, service, data, response=False):
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=response)


async def test_execute_action_on_an_entity(hass, fake, entry):
    lock = entity_id(hass, "lock", f"nuki-{LOCK_ID}-lock")
    result = await call(hass, "execute_action", {"action": "unlock", "entity_id": lock}, response=True)
    assert result == {
        "success": True,
        "results": [{"device": "Haustür", "nuki_id": LOCK_ID, "success": True, "attempts": 1,
                     "outcome": "success", "verified": True, "error": None}],
    }
    assert actions(fake) == [(LOCK_ID, 1)]
    # without asking for a response
    assert await call(hass, "execute_action", {"action": "lock", "device_id": device_id(hass, entry, LOCK_ID)}) is None
    assert actions(fake)[-1] == (LOCK_ID, 2)


async def test_bridge_target_means_every_device(hass, fake, entry):
    bridge = device_id(hass, entry, HARDWARE_ID)
    result = await call(hass, "execute_action", {"action": "lock", "device_id": [bridge, bridge]}, response=True)
    assert {r["nuki_id"] for r in result["results"]} == {LOCK_ID, OPENER_ID}
    assert sorted(actions(fake)) == sorted([(LOCK_ID, 2), (OPENER_ID, 2)])


async def test_open_only_for_a_single_device(hass, fake, entry):
    with pytest.raises(ServiceValidationError, match="only allowed for a single") as err:
        await call(hass, "execute_action", {"action": "open", "device_id": device_id(hass, entry, HARDWARE_ID)})
    assert err.value.translation_key == "open_single_device"
    assert err.value.translation_placeholders == {"action": "open"}
    both = [device_id(hass, entry, LOCK_ID), device_id(hass, entry, OPENER_ID)]
    with pytest.raises(ServiceValidationError, match="only allowed for a single"):
        await call(hass, "execute_action", {"action": "electric_strike_actuation", "device_id": both})
    assert actions(fake) == []
    await call(hass, "execute_action", {"action": "open", "device_id": both[0]})
    assert actions(fake) == [(LOCK_ID, 3)]


async def test_target_without_nuki_device(hass, fake, entry):
    other = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other", "x")}, name="Other"
    )
    for data in ({"device_id": "nonexistent"}, {"device_id": other.id}, {"entity_id": "light.nothing"}):
        with pytest.raises(ServiceValidationError, match="No Nuki device found"):
            await call(hass, "execute_action", {"action": "lock", **data})


async def test_failed_action_in_the_response(hass, fake):
    entry = await setup_entry(hass, options={"action_retries": 0})
    fake.queue("/lockAction", {"success": False}, {"success": False})
    lock = device_id(hass, entry, LOCK_ID)
    result = await call(hass, "execute_action", {"action": "unlock", "device_id": lock}, response=True)
    assert result["success"] is False
    item = result["results"][0]
    assert (item["success"], item["attempts"], item["outcome"], item["verified"]) == (False, 1, "not_executed", False)
    assert "Bridge reported failure" in item["error"]
    assert "ctoken" not in item["error"]
    with pytest.raises(HomeAssistantError, match="Bridge reported failure"):
        await call(hass, "execute_action", {"action": "unlock", "device_id": lock})


async def test_other_errors_in_the_response(hass, fake, entry):
    entry.runtime_data.api.token = None
    entry.runtime_data.api.web_token = None
    result = await call(hass, "execute_action", {"action": "lock", "device_id": device_id(hass, entry, LOCK_ID)},
                        response=True)
    assert result["results"][0]["outcome"] == "unknown"
    assert result["results"][0]["error"] == "Neither bridge nor web API configured"


async def test_bridge_maintenance(hass, fake, entry):
    bridge = device_id(hass, entry, HARDWARE_ID)
    await call(hass, "bridge_reboot", {"device_id": bridge})
    await call(hass, "bridge_fwupdate", {"entity_id": entity_id(hass, "lock", f"nuki-{LOCK_ID}-lock")})
    assert len(fake.requests("/reboot")) == 1
    assert len(fake.requests("/fwupdate")) == 1
    url = fake.callbacks[0]["url"]
    await call(hass, "bridge_delete_callback", {"device_id": bridge, "callback": url})
    assert fake.callbacks == []
    fake.callbacks.append({"id": 9, "url": "http://other/cb"})
    await call(hass, "bridge_delete_callback", {"device_id": bridge, "command": "http://other/cb"})
    assert fake.callbacks == []
    with pytest.raises(ServiceValidationError, match="callback URL is required"):
        await call(hass, "bridge_delete_callback", {"device_id": bridge})
    with pytest.raises(ServiceValidationError, match="No Nuki bridge found"):
        await call(hass, "bridge_reboot", {"device_id": "nonexistent"})


async def test_checkup_service(hass, fake, entry):
    result = await call(hass, "checkup", {}, response=True)
    assert result["status"] == "ok"
    assert [b["entry"] for b in result["bridges"]] == ["Haustür"]
    assert await call(hass, "checkup", {"device_id": device_id(hass, entry, HARDWARE_ID)}) is None
    fake.info["scanResults"][1]["rssi"] = -85
    await entry.runtime_data.async_refresh()
    result = await call(hass, "checkup", {"notify": True}, response=True)
    assert result["status"] == "warning"


async def test_checkup_without_entries(hass, fake, entry):
    await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError, match="No Nuki bridge is set up"):
        await call(hass, "checkup", {})


async def test_two_bridges_are_kept_apart(hass, fake, entry):
    second = make_entry(unique_id="other", data={"webhook_id": "e" * 64})
    await setup_entry(hass, second)
    lock = device_id(hass, entry, LOCK_ID)
    result = await call(hass, "execute_action", {"action": "unlock", "device_id": lock}, response=True)
    assert len(result["results"]) == 1
    assert len(actions(fake)) == 1
