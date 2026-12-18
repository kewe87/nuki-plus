"""Setting up, unloading and reloading an entry, and the device housekeeping."""

import logging

import pytest

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.nuki_ng import (
    _remove_legacy_devices,
    async_remove_config_entry_device,
)
from custom_components.nuki_ng.constants import CONF_WEBHOOK_ID, DOMAIN

from .conftest import (
    HARDWARE_ID,
    HOOK_ID,
    LOCK_ID,
    OPENER_ID,
    TOKEN,
    Reply,
    connect_error,
    entity_id,
    make_entry,
    setup_entry,
)


async def test_setup_registers_webhook_callback_and_devices(hass, fake, entry):
    assert entry.state is ConfigEntryState.LOADED
    assert HOOK_ID in hass.data["webhook"]
    assert fake.callbacks == [{"id": 0, "url": f"http://192.168.1.10:8123/api/webhook/{HOOK_ID}"}]
    devices = {d.name: d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)}
    assert set(devices) == {"Nuki Haustür", "Nuki Eingang", "Nuki Bridge"}
    assert devices["Nuki Haustür"].model == "Nuki Smart Lock 3.0 (Pro)"
    assert devices["Nuki Eingang"].model == "Nuki Opener"
    assert devices["Nuki Bridge"].model == "Hardware Bridge"
    assert devices["Nuki Bridge"].sw_version == "2.14.0"
    # The encrypted token works, so no other kind was tried
    assert all("ctoken" in q for _, path, q, _ in fake.calls if path == "/info")


async def test_old_entry_gets_a_secret_webhook_id_and_unique_id(hass, fake):
    entry = make_entry(unique_id=None)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != CONF_WEBHOOK_ID})
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.data[CONF_WEBHOOK_ID]) == 64
    assert entry.unique_id == str(HARDWARE_ID)


async def test_unique_id_is_not_taken_from_another_entry(hass, fake):
    make_entry(data={"address": "10.0.0.9"}).add_to_hass(hass)
    entry = await setup_entry(hass, make_entry(unique_id=None, data={CONF_WEBHOOK_ID: "e" * 64}))
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None


async def test_unreachable_bridge_retries_setup_and_cleans_up(hass, fake):
    fake.queue("/info", connect_error())
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert HOOK_ID not in hass.data.get("webhook", {})


async def test_rejected_token_starts_reauth(hass, fake):
    fake.auth_modes = set()
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)] == ["reauth"]


async def test_auto_mode_falls_back_to_hashed_token(hass, fake, caplog):
    fake.auth_modes = {"hashed"}
    with caplog.at_level(logging.WARNING):
        entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.api.active_auth == "hashed"
    assert "using the hashed token instead" in caplog.text
    # every later request uses the hashed token right away
    assert all("hash" in q for _, path, q, _ in fake.calls[-3:] if path in ("/list", "/log"))


async def test_fixed_auth_mode_is_used_directly(hass, fake):
    fake.auth_modes = {"plain"}
    entry = await setup_entry(hass, options={"auth_mode": "plain"})
    assert entry.state is ConfigEntryState.LOADED
    assert len(fake.requests("/info")) == 1


async def test_unload_removes_the_callback_and_webhook(hass, fake, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert fake.callbacks == []
    assert HOOK_ID not in hass.data["webhook"]
    assert getattr(entry, "runtime_data", None) is None


async def test_unload_survives_a_bridge_failure(hass, fake, entry):
    fake.queue("/callback/list", Reply(500, text="err"))
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_legacy_devices_are_removed(hass, fake):
    entry = make_entry()
    entry.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    old = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("id", LOCK_ID)}, name="old lock")
    stale = dev_reg.async_get_or_create(config_entry_id=entry.entry_id, identifiers={("id", 1234)}, name="gone")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert dev_reg.async_get(old.id) is None
    # A leftover of a device the bridge no longer knows stays until deleted by the user
    assert dev_reg.async_get(stale.id) is not None
    assert await async_remove_config_entry_device(hass, entry, dev_reg.async_get(stale.id))


def _device(hass, entry, nuki_id):
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, nuki_id) in device.identifiers:
            return device
    raise AssertionError(nuki_id)


async def test_only_vanished_devices_can_be_deleted(hass, fake, entry):
    lock = _device(hass, entry, LOCK_ID)
    assert not await async_remove_config_entry_device(hass, entry, lock)
    del fake.devices[OPENER_ID]
    await entry.runtime_data.async_refresh()
    opener = _device(hass, entry, OPENER_ID)
    assert await async_remove_config_entry_device(hass, entry, opener)
    # Without a running coordinator everything may go
    entry.runtime_data, coordinator = None, entry.runtime_data
    assert await async_remove_config_entry_device(hass, entry, lock)
    entry.runtime_data = coordinator


async def test_legacy_cleanup_keeps_current_devices(hass, fake, entry):
    dev_reg = dr.async_get(hass)
    before = len(dr.async_entries_for_config_entry(dev_reg, entry.entry_id))
    _remove_legacy_devices(hass, entry, entry.runtime_data)
    assert len(dr.async_entries_for_config_entry(dev_reg, entry.entry_id)) == before


async def test_reauth_reloads_without_update_listener(hass, fake, entry, caplog):
    """HA 2026.12 no longer reloads after re-authentication when an update listener exists."""
    assert not entry.update_listeners
    old = entry.runtime_data
    result = await entry.start_reauth_flow(hass)
    await hass.config_entries.flow.async_configure(result["flow_id"], {"token": TOKEN})
    await hass.async_block_till_done()
    assert entry.runtime_data is not old
    assert "update listener" not in caplog.text


async def test_webhook_handler_is_registered_local_only(hass, fake, entry):
    info = hass.data["webhook"][HOOK_ID]
    assert info.local_only is True
    assert info.allowed_methods == {"POST", "HEAD"}
    webhook.async_unregister(hass, HOOK_ID)


async def test_deleting_the_entry_removes_only_our_callback(hass, fake, entry, hass_storage):
    legacy = f"http://old:8123/api/webhook/nuki_ng_bridge_hook_{entry.entry_id}"
    fake.callbacks += [{"id": 7, "url": "http://other-system/cb"}, {"id": 8, "url": legacy}]
    await entry.runtime_data.action(LOCK_ID, "unlock")  # something for the health store
    await hass.async_block_till_done()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.callbacks == [{"id": 7, "url": "http://other-system/cb"}]
    assert f"nuki_ng.{entry.entry_id}.health" not in hass_storage


async def test_deleting_works_with_an_unreachable_bridge(hass, fake, entry, caplog):
    await hass.config_entries.async_unload(entry.entry_id)
    fake.queue("/info", connect_error())
    assert (await hass.config_entries.async_remove(entry.entry_id))["require_restart"] is False
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert "Could not remove the callback from the bridge" in caplog.text


async def test_deleting_a_web_only_entry_does_not_ask_a_bridge(hass, fake):
    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    await hass.config_entries.async_remove(entry.entry_id)
    assert not fake.requests("/callback/list")


async def test_deleting_with_a_fixed_token_kind(hass, fake):
    fake.auth_modes = {"hashed"}
    entry = await setup_entry(hass, options={"auth_mode": "hashed"})
    await hass.config_entries.async_unload(entry.entry_id)
    fake.callbacks.append({"id": 5, "url": f"http://somewhere{'/api/webhook/' + HOOK_ID}"})
    await hass.config_entries.async_remove(entry.entry_id)
    assert fake.callbacks == []


SECOND_LOCK_ID = 0x4B5C6D7E


def _find(hass, entry, nuki_id):
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, nuki_id) in device.identifiers:
            return device
    return None


class _Clock:
    """Stands in for dt_util in the stale check (freezing time stalls the request pacing)."""

    def __init__(self):
        from homeassistant.util import dt as dt_util

        self.now = dt_util.utcnow()

    def utcnow(self):
        return self.now

    def tick(self, delta):
        self.now += delta


@pytest.fixture
def freezer(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr("custom_components.nuki_ng.dt_util", clock)
    return clock


async def _poll(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def _entities_of(hass, entry, nuki_id):
    from homeassistant.helpers import entity_registry as er

    device = _find(hass, entry, nuki_id)
    return er.async_entries_for_device(er.async_get(hass), device.id) if device else []


async def test_newly_paired_lock_gets_its_entities_without_reload(hass, fake):
    from .conftest import lock_item

    entry = await setup_entry(hass, data={"web_token": ""})
    item = lock_item()
    item.update(nukiId=SECOND_LOCK_ID, name="Keller")
    fake.devices[SECOND_LOCK_ID] = item
    await _poll(hass, entry)

    device = _find(hass, entry, SECOND_LOCK_ID)
    assert device is not None and device.name == "Nuki Keller"
    lock = hass.states.get("lock.nuki_keller_lock")
    assert lock is not None and lock.state == "locked"
    assert len(_entities_of(hass, entry, SECOND_LOCK_ID)) == len(_entities_of(hass, entry, LOCK_ID))
    # Polling again adds nothing twice
    states = len(hass.states.async_all())
    await _poll(hass, entry)
    assert len(hass.states.async_all()) == states


async def test_unpaired_lock_is_removed_after_a_while(hass, fake, freezer, caplog):
    from custom_components.nuki_ng import STALE_DEVICE_TIME

    entry = await setup_entry(hass, data={"web_token": ""})
    removed = fake.devices.pop(LOCK_ID)
    await _poll(hass, entry)
    assert _find(hass, entry, LOCK_ID) is not None, "a short gap removes nothing"

    # The lock comes back before the time is up: the clock starts over
    fake.devices[LOCK_ID] = removed
    await _poll(hass, entry)
    freezer.tick(STALE_DEVICE_TIME)
    fake.devices.pop(LOCK_ID)
    await _poll(hass, entry)
    assert _find(hass, entry, LOCK_ID) is not None

    freezer.tick(STALE_DEVICE_TIME)
    caplog.set_level(logging.INFO)
    await _poll(hass, entry)
    assert _find(hass, entry, LOCK_ID) is None
    assert _entities_of(hass, entry, LOCK_ID) == []
    assert hass.states.get("lock.nuki_haustur_lock") is None
    assert "Removing Nuki Haustür, the bridge no longer reports it" in caplog.text
    assert _find(hass, entry, OPENER_ID) is not None
    assert _find(hass, entry, HARDWARE_ID) is not None

    # Paired again: device and entities come back
    fake.devices[LOCK_ID] = removed
    await _poll(hass, entry)
    assert _find(hass, entry, LOCK_ID) is not None
    assert hass.states.get("lock.nuki_haustur_lock").state == "locked"


async def test_nothing_is_removed_while_the_bridge_reports_no_devices_or_fails(hass, fake, freezer):
    from custom_components.nuki_ng import STALE_DEVICE_TIME

    entry = await setup_entry(hass, data={"web_token": ""})
    saved = dict(fake.devices)
    fake.devices.clear()
    await _poll(hass, entry)
    freezer.tick(STALE_DEVICE_TIME * 2)
    await _poll(hass, entry)
    assert _find(hass, entry, LOCK_ID) is not None

    fake.devices.update(saved)
    fake.devices.pop(LOCK_ID)
    entry.runtime_data.last_update_success = False
    entry.runtime_data.async_update_listeners()
    freezer.tick(STALE_DEVICE_TIME * 2)
    entry.runtime_data.async_update_listeners()
    assert _find(hass, entry, LOCK_ID) is not None


async def test_bridge_device_is_never_removed_as_stale(hass, fake, freezer):
    from custom_components.nuki_ng import STALE_DEVICE_TIME

    entry = await setup_entry(hass, data={"web_token": ""})
    del fake.info["ids"]
    await _poll(hass, entry)
    freezer.tick(STALE_DEVICE_TIME * 2)
    await _poll(hass, entry)
    assert _find(hass, entry, HARDWARE_ID) is not None


async def test_web_only_entry_has_no_phantom_bridge(hass, fake, freezer):
    """Issue #1: without a bridge, health and check-up hung on a bridge device with the id None.

    It was removed as stale and added again on every update, entities and all.
    """
    from custom_components.nuki_ng import STALE_DEVICE_TIME, web_device_id

    entry = await setup_entry(hass, data={"address": "", "token": ""}, unique_id=None)
    web = _find(hass, entry, web_device_id(entry))
    assert web is not None and web.name == "Nuki Web" and web.entry_type is dr.DeviceEntryType.SERVICE
    assert _find(hass, entry, "None") is None
    health = entity_id(hass, "sensor", f"nuki-bridge-{web_device_id(entry)}-health")
    assert er.async_get(hass).async_get(health).device_id == web.id
    first = hass.states.get(health)
    assert first is not None
    for _ in range(3):
        freezer.tick(STALE_DEVICE_TIME)
        await _poll(hass, entry)
    assert _find(hass, entry, web_device_id(entry)) is not None
    assert hass.states.get(health) is not None
    assert hass.states.get(health).last_changed == first.last_changed, "never removed and added again"


async def test_web_only_entry_moves_off_the_old_phantom_bridge(hass, fake):
    from custom_components.nuki_ng import web_device_id

    entry = make_entry(data={"address": "", "token": ""}, unique_id=None)
    entry.add_to_hass(hass)
    phantom = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, "None")}, name="Nuki Bridge")
    old = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "nuki-bridge-None-health", config_entry=entry, device_id=phantom.id, suggested_object_id="nuki_bridge_gesundheit"
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get(phantom.id) is None
    moved = er.async_get(hass).async_get(old.entity_id)
    assert moved is not None, "the entity keeps its id and history"
    assert moved.unique_id == f"nuki-bridge-{web_device_id(entry)}-health"
    assert moved.device_id == _find(hass, entry, web_device_id(entry)).id
