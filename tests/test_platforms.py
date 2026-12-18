"""What the entities show and what they send to the bridge or the web API."""

import pytest
from homeassistant.const import ATTR_ENTITY_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.nuki_ng.constants import DOMAIN

from .conftest import (
    HARDWARE_ID,
    HOOK_ID,
    LOCK_ID,
    OPENER_ID,
    WEB_LOCK_ID,
    WEB_OPENER_ID,
    Reply,
    entity_id,
    setup_entry,
)


async def enable_all(hass, entry):
    """Enable the entities that are disabled by default and reload."""
    registry = er.async_get(hass)
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.disabled_by is not None:
            registry.async_update_entity(item.entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def push(entry, dev_id, **fields):
    coordinator = entry.runtime_data
    coordinator._apply_callback({"nukiId": dev_id, "deviceType": coordinator.device_data(dev_id)["deviceType"], **fields})


def actions(fake):
    return [(int(q["nukiId"]), int(q["action"])) for _, _, q, _ in fake.requests("/lockAction")]


def state(hass, platform, dev_id, suffix):
    return hass.states.get(entity_id(hass, platform, f"nuki-{dev_id}-{suffix}"))


def bridge_state(hass, platform, suffix):
    return hass.states.get(entity_id(hass, platform, f"nuki-bridge-{HARDWARE_ID}-{suffix}"))


# ---- lock ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"state": 3}, "unlocked"),
        ({"state": 2}, "unlocking"),
        ({"state": 4}, "locking"),
        ({"state": 5}, "open"),
        ({"state": 7}, "opening"),
        ({"state": 254}, "jammed"),
        ({"state": 255}, STATE_UNKNOWN),
        ({"state": 1, "mode": 3}, "unlocked"),
    ],
)
async def test_lock_states(hass, fake, entry, fields, expected):
    push(entry, LOCK_ID, **fields)
    assert state(hass, "lock", LOCK_ID, "lock").state == expected


async def test_lock_services(hass, fake, entry):
    lock = entity_id(hass, "lock", f"nuki-{LOCK_ID}-lock")
    for service in ("unlock", "lock", "open"):
        await hass.services.async_call("lock", service, {ATTR_ENTITY_ID: lock}, blocking=True)
    assert actions(fake) == [(LOCK_ID, 1), (LOCK_ID, 2), (LOCK_ID, 3)]


async def test_opener_lock_ends_continuous_mode_first(hass, fake, entry):
    push(entry, OPENER_ID, mode=3)
    opener = entity_id(hass, "lock", f"nuki-{OPENER_ID}-lock")
    assert hass.states.get(opener).state == "unlocked"
    await hass.services.async_call("lock", "lock", {ATTR_ENTITY_ID: opener}, blocking=True)
    assert actions(fake) == [(OPENER_ID, 5), (OPENER_ID, 2)]


async def test_failed_lock_action_raises(hass, fake):
    entry = await setup_entry(hass, options={"action_retries": 0})
    fake.queue("/lockAction", {"success": False})
    with pytest.raises(HomeAssistantError, match="failed after 1 attempt") as err:
        await hass.services.async_call(
            "lock", "unlock", {ATTR_ENTITY_ID: entity_id(hass, "lock", f"nuki-{LOCK_ID}-lock")}, blocking=True
        )
    assert err.value.translation_key == "action_failed"
    assert err.value.translation_placeholders["name"] == "Haustür"
    assert err.value.translation_placeholders["attempts"] == "1"
    assert entry.runtime_data.failed_actions == 1


async def test_device_gone_from_bridge_is_unavailable(hass, fake, entry):
    del fake.devices[OPENER_ID]
    await entry.runtime_data.async_refresh()
    assert state(hass, "lock", OPENER_ID, "lock").state == STATE_UNAVAILABLE
    assert state(hass, "lock", LOCK_ID, "lock").state == "locked"


# ---- binary sensors ---------------------------------------------------------


async def test_binary_sensors(hass, fake, entry):
    assert state(hass, "binary_sensor", LOCK_ID, "battery_low").state == "off"
    assert state(hass, "binary_sensor", LOCK_ID, "state").state == "off"
    assert state(hass, "binary_sensor", LOCK_ID, "state").attributes["timestamp"] == "2026-12-07T10:00:00+00:00"
    assert state(hass, "binary_sensor", LOCK_ID, "door_state").state == "off"
    push(entry, LOCK_ID, batteryCritical=True, batteryCharging=True, keypadBatteryCritical=True,
         doorsensorState=3, state=3)
    assert state(hass, "binary_sensor", LOCK_ID, "battery_low").state == "on"
    assert state(hass, "binary_sensor", LOCK_ID, "battery_charging").state == "on"
    assert state(hass, "binary_sensor", LOCK_ID, "keypad_battery_low").state == "on"
    assert state(hass, "binary_sensor", LOCK_ID, "door_state").state == "on"
    assert state(hass, "binary_sensor", LOCK_ID, "state").state == "on"
    push(entry, LOCK_ID, doorsensorState=4, state=255)
    assert state(hass, "binary_sensor", LOCK_ID, "door_state").state == STATE_UNKNOWN
    assert state(hass, "binary_sensor", LOCK_ID, "state").state == STATE_UNKNOWN
    # the opener has no battery charging, keypad or door sensor
    assert hass.states.get("binary_sensor.nuki_eingang_battery_charging") is None
    assert hass.states.get("binary_sensor.nuki_eingang_door_open") is None
    ring = state(hass, "binary_sensor", OPENER_ID, "ring_action")
    assert ring.state == "off"
    assert ring.attributes["timestamp"] == "2026-12-07T09:00:00+00:00"


async def test_bridge_binary_sensors(hass, fake, entry, hass_client_no_auth):
    connected = bridge_state(hass, "binary_sensor", "connected")
    assert connected.state == "on"
    assert connected.attributes["wifiFirmwareVersion"] == "1.2.0"
    reachable = bridge_state(hass, "binary_sensor", "callback_reachable")
    assert reachable.state == "on"
    assert reachable.attributes["last_push"] is None
    assert reachable.attributes["auth_mode"] == "encrypted"
    push(entry, LOCK_ID, state=3)
    await entry.runtime_data.async_refresh()
    reachable = bridge_state(hass, "binary_sensor", "callback_reachable")
    assert reachable.attributes["last_push"] is not None
    assert reachable.attributes["rejected_pushes"] == 0
    # no secret webhook URL in the attributes
    assert HOOK_ID not in str(bridge_state(hass, "binary_sensor", "callback_set").attributes)
    fake.info["serverConnected"] = False
    await entry.runtime_data.async_refresh()
    assert bridge_state(hass, "binary_sensor", "connected").state == "off"


# ---- sensors ----------------------------------------------------------------


async def test_device_sensors(hass, fake, entry):
    assert state(hass, "sensor", LOCK_ID, "battery").state == "80"
    assert state(hass, "sensor", LOCK_ID, "state").state == "locked"
    assert state(hass, "sensor", LOCK_ID, "rssi").state == "-60"
    assert state(hass, "sensor", LOCK_ID, "door_state").state == "door closed"
    assert state(hass, "sensor", LOCK_ID, "version").state == "4.2.1"
    last_log = state(hass, "sensor", LOCK_ID, "last_log")
    assert last_log.state == "Kevin"
    assert last_log.attributes["action"] == "lock"
    assert last_log.attributes["timestamp"].isoformat() == "2026-12-07T09:30:00+00:00"
    unlock = state(hass, "sensor", LOCK_ID, "last_unlock_user")
    assert unlock.state == "Anna"
    assert unlock.attributes["action"] == "unlatch"
    # the opener has no unlock log entry
    assert hass.states.get("sensor.nuki_eingang_last_unlock_user") is None
    push(entry, LOCK_ID, batteryChargeState=True)
    assert state(hass, "sensor", LOCK_ID, "battery").state == "80"


@pytest.mark.parametrize(
    ("fields", "value", "icon"),
    [
        ({"state": 1, "doorsensorState": 2}, "Closed & Locked", "mdi:door-closed-lock"),
        ({"state": 3, "doorsensorState": 2}, "Closed & Unlocked", "mdi:door-closed"),
        ({"state": 3, "doorsensorState": 3}, "Open", "mdi:door-open"),
        ({"state": 1, "doorsensorState": 16}, STATE_UNKNOWN, "mdi:door"),
    ],
)
async def test_door_security_state(hass, fake, entry, fields, value, icon):
    push(entry, LOCK_ID, **fields)
    sensor = state(hass, "sensor", LOCK_ID, "door_security_state")
    assert sensor.state == value
    assert sensor.attributes["icon"] == icon


async def test_bridge_sensors(hass, fake, entry):
    assert bridge_state(hass, "sensor", "version").state == "2.14.0"
    assert bridge_state(hass, "sensor", "wifi_version").state == "1.2.0"
    restart = bridge_state(hass, "sensor", "last_restart").state
    assert restart.startswith(fake.boot.isoformat()[:16])
    assert bridge_state(hass, "sensor", "failed_actions").state == "0"
    health = bridge_state(hass, "sensor", "health")
    assert health.state == "ok"
    assert health.attributes["problems"] == []
    errors = bridge_state(hass, "sensor", "uart_errors")
    assert errors.state == "0"
    assert errors.attributes["restarts_24h"] == 0
    assert errors.attributes["log_read_at"] is not None


async def test_last_action_sensor(hass, fake, entry):
    sensor = state(hass, "sensor", LOCK_ID, "last_action")
    assert sensor.state == STATE_UNKNOWN
    assert sensor.attributes["total"] == 0
    await entry.runtime_data.action(LOCK_ID, "unlock")
    await hass.async_block_till_done()
    sensor = state(hass, "sensor", LOCK_ID, "last_action")
    assert float(sensor.state) >= 0
    assert sensor.attributes["action"] == "unlock"
    assert sensor.attributes["success"] is True
    assert sensor.attributes["confirmed_by"] == "bridge"
    assert sensor.attributes["actions_24h"] == 1
    assert sensor.attributes["total"] == 1


async def test_weak_signal_shows_in_health(hass, fake, entry):
    fake.info["scanResults"][0]["rssi"] = -95
    await entry.runtime_data.async_refresh()
    health = bridge_state(hass, "sensor", "health")
    assert health.state == "problem"
    assert any("Haustür" in p for p in health.attributes["problems"])


# ---- switches and select ----------------------------------------------------


async def test_auth_entries(hass, fake, entry):
    await enable_all(hass, entry)
    kevin = state(hass, "switch", LOCK_ID, "auth1_auth_entry")
    assert kevin.state == "on"
    assert kevin.name == "Nuki Haustür Authorization: Kevin"
    registry = er.async_get(hass)
    # the kind of authorization picks the icon in icons.json
    assert registry.async_get(kevin.entity_id).translation_key == "auth_entry_app"
    assert kevin.attributes["Lock count"] == 5
    code = state(hass, "switch", LOCK_ID, "auth2_auth_entry")
    assert code.state == "off"
    assert registry.async_get(code.entity_id).translation_key == "auth_entry_code"
    assert code.name == "Nuki Haustür Authorization: Code"

    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: kevin.entity_id}, blocking=True)
    post = fake.requests(f"/smartlock/{WEB_LOCK_ID}/auth/auth1", "POST")
    assert post[-1][3] == {"enabled": False}
    assert hass.states.get(kevin.entity_id).state == "off"
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: code.entity_id}, blocking=True)
    assert fake.auths[WEB_LOCK_ID][1]["enabled"] is True
    assert hass.states.get(code.entity_id).state == "on"

    # an authorization deleted in the app becomes unavailable
    fake.auths[WEB_LOCK_ID].pop(0)
    await entry.runtime_data.async_refresh()
    assert hass.states.get(kevin.entity_id).state == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError, match="Invalid auth entry"):
        await entry.runtime_data.update_web_auth(LOCK_ID, {}, {"enabled": True})


async def test_auth_entries_are_disabled_by_default(hass, fake, entry):
    registry = er.async_get(hass)
    item = registry.async_get(entity_id(hass, "switch", f"nuki-{LOCK_ID}-auth1_auth_entry"))
    assert item.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_lock_config_switches(hass, fake, entry):
    auto_lock = state(hass, "switch", LOCK_ID, "auto_lock")
    assert auto_lock.state == "off"
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: auto_lock.entity_id}, blocking=True)
    # current config read first, other fields are kept
    written = fake.requests(f"/smartlock/{WEB_LOCK_ID}/advanced/config", "POST")[-1][3]
    assert written == {"autoLock": True, "lngTimeout": 20}
    assert hass.states.get(auto_lock.entity_id).state == "on"
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: auto_lock.entity_id}, blocking=True)
    assert hass.states.get(auto_lock.entity_id).state == "off"

    button = state(hass, "switch", LOCK_ID, "button_enabled")
    assert button.state == "on"
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: button.entity_id}, blocking=True)
    assert fake.web[0]["config"]["buttonEnabled"] is False
    assert hass.states.get(button.entity_id).state == "off"
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: button.entity_id}, blocking=True)
    assert hass.states.get(button.entity_id).state == "on"


async def test_failed_config_write_keeps_the_cache(hass, fake, entry):
    auto_lock = state(hass, "switch", LOCK_ID, "auto_lock")
    fake.queue(f"/smartlock/{WEB_LOCK_ID}/advanced/config", Reply(500, text="err"))
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: auto_lock.entity_id}, blocking=True)
    assert hass.states.get(auto_lock.entity_id).state == "off"
    assert entry.runtime_data.data["devices"][LOCK_ID]["advancedConfig"]["autoLock"] is False


async def test_ring_suppression_switches_and_select(hass, fake, entry):
    await enable_all(hass, entry)
    ring = state(hass, "switch", OPENER_ID, "ring_suppression")
    rto = state(hass, "switch", OPENER_ID, "ring_suppression_rto")
    cm = state(hass, "switch", OPENER_ID, "ring_suppression_cm")
    select = state(hass, "select", OPENER_ID, "ring_suppression")
    assert (ring.state, rto.state, cm.state) == ("on", "off", "off")
    assert select.state == "Ring"
    assert len(select.attributes["options"]) == 8

    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: rto.entity_id}, blocking=True)
    assert fake.web[1]["openerAdvancedConfig"] == {"doorbellSuppression": 6, "soundLevel": 100}
    assert hass.states.get(select.entity_id).state == "Ring & Ring to Open"
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: ring.entity_id}, blocking=True)
    assert fake.web[1]["openerAdvancedConfig"]["doorbellSuppression"] == 2

    await hass.services.async_call(
        "select", "select_option", {ATTR_ENTITY_ID: select.entity_id, "option": "On (suppress all)"}, blocking=True
    )
    assert fake.web[1]["openerAdvancedConfig"]["doorbellSuppression"] == 7
    assert hass.states.get(cm.entity_id).state == "on"
    # the lock has no ring suppression
    assert hass.states.get("select.nuki_haustur_ring_suppression") is None


async def test_continuous_mode_switch(hass, fake, entry):
    await enable_all(hass, entry)
    switch = state(hass, "switch", OPENER_ID, "continuous_mode")
    assert switch.state == "off"
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: switch.entity_id}, blocking=True)
    assert actions(fake) == [(OPENER_ID, 4)]
    await entry.runtime_data.async_refresh()
    switch = hass.states.get(switch.entity_id)
    assert switch.state == "on"
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: switch.entity_id}, blocking=True)
    assert actions(fake)[-1] == (OPENER_ID, 5)


# ---- buttons ------------------------------------------------------------------


async def test_buttons(hass, fake, entry):
    for suffix, path in (("reboot", "/reboot"), ("fw_update", "/fwupdate")):
        button = bridge_state(hass, "button", suffix)
        await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: button.entity_id}, blocking=True)
        assert len(fake.requests(path)) == 1
    checkup = bridge_state(hass, "button", "checkup")
    await hass.services.async_call("button", "press", {ATTR_ENTITY_ID: checkup.entity_id}, blocking=True)
    assert entry.runtime_data.last_checkup["status"] == "ok"


async def test_web_only_has_no_bridge_entities(hass, fake):
    await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    ids = [s.entity_id for s in hass.states.async_all()]
    assert "button.nuki_web_check_up" in ids
    assert "sensor.nuki_web_health" in ids
    assert not [i for i in ids if "nuki_bridge" in i]
    assert not [i for i in ids if i.startswith("event.")]
    assert not [i for i in ids if i.endswith("_signal_strength")]
    assert hass.states.get(entity_id(hass, "sensor", f"nuki-{WEB_OPENER_ID}-state")).state == "online"


# ---- update -------------------------------------------------------------------


async def test_firmware_update_entity(hass, fake, entry, hass_ws_client):
    lock = state(hass, "update", LOCK_ID, "firmware")
    assert lock.state == "on"
    assert lock.attributes["installed_version"] == "4.2.1"
    assert lock.attributes["latest_version"] == "4.3.0"
    assert lock.attributes["release_summary"] == "Better battery"
    assert lock.attributes["release_url"] == "https://help.nuki.io/hc/en-001/articles/1"
    assert lock.attributes["title"] == "Nuki Smart Lock 3.0 (Pro)"
    opener = state(hass, "update", OPENER_ID, "firmware")
    assert opener.state == "off"
    assert opener.attributes["latest_version"] == "1.8.1"
    assert opener.attributes["release_summary"] is None

    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "update/release_notes", "entity_id": lock.entity_id})
    notes = (await client.receive_json())["result"]
    assert notes.startswith("- Better battery")
    assert "Nuki installs updates by itself" in notes
    await client.send_json({"id": 2, "type": "update/release_notes", "entity_id": opener.entity_id})
    assert (await client.receive_json())["result"] is None


async def test_firmware_links_follow_the_language(hass, fake, entry, hass_ws_client):
    hass.config.language = "de"
    entry.runtime_data.async_update_listeners()
    lock = state(hass, "update", LOCK_ID, "firmware")
    assert lock.attributes["release_url"] == "https://help.nuki.io/hc/de/articles/1"
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "update/release_notes", "entity_id": lock.entity_id})
    assert "Nuki installiert Updates selbst" in (await client.receive_json())["result"]


async def test_unknown_firmware_version(hass, fake):
    fake.devices[LOCK_ID]["firmwareVersion"] = None
    await setup_entry(hass)
    lock = state(hass, "update", LOCK_ID, "firmware")
    assert lock.attributes["installed_version"] is None
    assert lock.state == STATE_UNKNOWN


async def test_platforms_use_the_domain(hass, fake, entry):
    platforms = {e.platform for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert platforms == {DOMAIN}
