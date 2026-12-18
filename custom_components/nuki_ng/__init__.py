from __future__ import annotations

import re

import asyncio
import logging
import secrets
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant.components import webhook
from homeassistant.components.diagnostics import async_redact_data
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, ServiceCall, callback, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.device_registry import DeviceEntry, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.json import JsonValueType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .constants import AUTH_AUTO, CONF_AUTH_MODE, CONF_WEBHOOK_ID, DOMAIN, OPEN_ACTIONS, PLATFORMS
from .nuki import (
    ALL_ACTIONS,
    LEGACY_HOOK_PREFIX,
    JsonDict,
    NukiActionFailed,
    NukiConfigEntry,
    NukiCoordinator,
    NukiInterface,
    redact,
)

# Deleting an entry must not hang on an unreachable bridge.
REMOVE_TIMEOUT = 15

# A device the bridge no longer reports is removed after this time, so a
# short gap in the device list (bridge restart, web API hiccup) removes nothing.
STALE_DEVICE_TIME = timedelta(minutes=30)

TO_REDACT = {"token", "web_token", CONF_WEBHOOK_ID}

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)


# ------------------------------------------------------
#  Home Assistant Setup
# ------------------------------------------------------

async def async_setup_entry(hass: HomeAssistant, entry: NukiConfigEntry) -> bool:
    if not entry.data.get(CONF_WEBHOOK_ID):
        # Secret, random webhook id (older versions derived it from the
        # entry id). The old callback is removed from the bridge on refresh.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WEBHOOK_ID: secrets.token_hex(32)}
        )
    data = {**entry.data, **entry.options}
    _LOGGER.debug("async_setup_entry: %s", async_redact_data(data, TO_REDACT))

    coordinator = NukiCoordinator(hass, entry, data)
    entry.runtime_data = coordinator
    await coordinator.async_start()

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await coordinator.unload()
        raise

    hardware_id = coordinator.info_data().get("ids", {}).get("hardwareId")
    if entry.unique_id is None and hardware_id is not None:
        others = [
            other for other in hass.config_entries.async_entries(DOMAIN)
            if other.unique_id == str(hardware_id)
        ]
        if not others:
            hass.config_entries.async_update_entry(entry, unique_id=str(hardware_id))

    _remove_legacy_devices(hass, entry, coordinator)
    _migrate_web_only(hass, entry, coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(coordinator.async_add_listener(_stale_device_remover(hass, entry, coordinator)))
    if not hasattr(config_entries, "OptionsFlowWithReload"):  # pragma: no cover - HA < 2025.8
        # Newer versions reload through the options flow: HA 2026.12 drops
        # support for an update listener next to the reload after re-authentication.
        entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


def web_device_id(entry: config_entries.ConfigEntry) -> str:
    """Device id of the web account: without a bridge, health and check-up belong to it."""
    return f"web-{entry.entry_id}"


def _current_ids(coordinator: NukiCoordinator) -> set[str]:
    """Device ids this entry provides right now: the devices and the bridge (or the web account)."""
    ids = {str(dev_id) for dev_id in ((coordinator.data or {}).get("devices") or {})}
    if not coordinator.api.can_bridge():
        ids.add(web_device_id(coordinator.entry))
    elif (bridge_id := coordinator.info_data().get("ids", {}).get("hardwareId")) is not None:
        ids.add(str(bridge_id))
    return ids


def _migrate_web_only(hass: HomeAssistant, entry: NukiConfigEntry, coordinator: NukiCoordinator) -> None:
    """Move health and check-up of a web-only entry off the phantom bridge device.

    Up to 0.7.6 they hung on a bridge device with the id None. That device was
    removed as stale and added again on every update, and with it its entities.
    The entities keep their entity ids and history.
    """
    if coordinator.api.can_bridge():
        return
    ent_reg = er.async_get(hass)
    old_prefix, new_prefix = "nuki-bridge-None-", f"nuki-bridge-{web_device_id(entry)}-"
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.unique_id.startswith(old_prefix):
            new_unique_id = new_prefix + entity.unique_id.removeprefix(old_prefix)
            if ent_reg.async_get_entity_id(entity.domain, DOMAIN, new_unique_id) is None:
                # Off the old device first, or removing that device would take the entity with it
                ent_reg.async_update_entity(entity.entity_id, new_unique_id=new_unique_id, device_id=None)
            else:
                ent_reg.async_remove(entity.entity_id)
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if any(ident[0] == DOMAIN and ident[1] in (None, "None") for ident in device.identifiers):
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


def _remove_legacy_devices(hass: HomeAssistant, entry: NukiConfigEntry, coordinator: NukiCoordinator) -> None:
    """Remove devices left over from older versions (identifier ("id", <nukiId>)).

    They show up as a second, empty device next to the real one. Only removed
    when the real device of the same Nuki id exists.
    """
    current = _current_ids(coordinator)
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if any(ident[0] == DOMAIN for ident in device.identifiers):
            continue
        legacy = {str(ident[1]) for ident in device.identifiers if ident[0] == "id"}
        if legacy and legacy <= current:
            _LOGGER.info("Removing the leftover device %s of an older version", device.name)
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


def _stale_device_remover(
    hass: HomeAssistant, entry: NukiConfigEntry, coordinator: NukiCoordinator
) -> Callable[[], None]:
    """Remove locks and openers that the bridge stopped reporting (unpaired).

    Only while the updates work and the bridge still reports other devices,
    and only after STALE_DEVICE_TIME. The bridge device itself is never removed.
    """
    missing_since: dict[str, datetime] = {}

    @callback
    def _check() -> None:
        devices = (coordinator.data or {}).get("devices")
        if not coordinator.last_update_success or not devices:
            return
        current = _current_ids(coordinator)
        now = dt_util.utcnow()
        dev_reg = dr.async_get(hass)
        gone: set[str] = set()
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            ids = {str(ident[1]) for ident in device.identifiers if ident[0] == DOMAIN}
            if not ids or ids & current or entry.unique_id in ids:
                continue
            gone.add(device.id)
            since = missing_since.setdefault(device.id, now)
            if now - since >= STALE_DEVICE_TIME:
                _LOGGER.info("Removing %s, the bridge no longer reports it", device.name)
                dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)
        for device_id in set(missing_since) - gone:
            del missing_since[device_id]

    return _check


@callback
def async_add_new_entities(
    hass: HomeAssistant,
    entry: NukiConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build: Callable[[], Iterable[Entity]],
) -> None:
    """Add the entities of build() now and whenever new ones turn up.

    A lock paired later, a new authorization or a newly reported feature gets
    its entities without a reload. An entity is added again once it was removed
    (its device removed as stale and paired again later).
    """
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _add() -> None:
        new = [entity for entity in build() if entity.unique_id not in known]
        for entity in new:
            uid = entity.unique_id
            assert uid is not None  # every Nuki entity has a unique id
            known.add(uid)
            entity.async_on_remove(partial(known.discard, uid))
        if new:
            async_add_entities(new)

    _add()
    entry.async_on_unload(coordinator.async_add_listener(_add))


async def async_remove_config_entry_device(hass: HomeAssistant, entry: NukiConfigEntry, device: DeviceEntry) -> bool:
    """Allow deleting a device in the UI once the bridge no longer reports it."""
    coordinator: NukiCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        return True
    ids = {str(ident[1]) for ident in device.identifiers if ident[0] in (DOMAIN, "id")}
    return not ids & _current_ids(coordinator) or not any(ident[0] == DOMAIN for ident in device.identifiers)


async def _async_options_updated(hass: HomeAssistant, entry: NukiConfigEntry) -> None:  # pragma: no cover - HA < 2025.8
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: NukiConfigEntry) -> bool:
    coordinator = entry.runtime_data
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Home Assistant drops entry.runtime_data after a successful unload.
        await coordinator.unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: NukiConfigEntry) -> None:
    """Remove our own callback from the bridge and the stored diagnostics.

    Best effort: an unreachable bridge never blocks deleting the entry.
    Callbacks of other systems are never touched.
    """
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.health").async_remove()
    data = {**entry.data, **entry.options}
    hook_id = data.get(CONF_WEBHOOK_ID)
    api = NukiInterface(
        hass,
        bridge=data.get("address"),
        token=data.get("token"),
        auth_mode=data.get(CONF_AUTH_MODE, AUTH_AUTO),
    )
    if not api.can_bridge() or not hook_id:
        return
    own = (webhook.async_generate_path(hook_id), webhook.async_generate_path(f"{LEGACY_HOOK_PREFIX}{entry.entry_id}"))
    try:
        async with asyncio.timeout(REMOVE_TIMEOUT):
            if api.auth_mode == AUTH_AUTO:
                await api.resolve_auth()
            for item in await api.bridge_callbacks():
                if str(item["url"]).endswith(own):
                    await api.bridge_remove_callback(item["url"])
                    _LOGGER.info("Removed the callback of %s from the bridge", entry.title)
    except (HomeAssistantError, TimeoutError) as err:
        _LOGGER.info("Could not remove the callback from the bridge: %s", redact(err))


def _coordinators(hass: HomeAssistant) -> list[NukiCoordinator]:
    return [
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if getattr(entry, "runtime_data", None) is not None
    ]


def _resolve_targets(hass: HomeAssistant, call: ServiceCall) -> list[tuple[NukiCoordinator, int, bool]]:
    """Map the service target to (coordinator, nuki device id, via_bridge).

    Only the targeted devices are used. Targeting the bridge device (or an
    entity of it) selects all devices connected to that bridge.
    """
    device_ids = set(cv.ensure_list(call.data.get("device_id", [])))
    ent_reg = er.async_get(hass)
    for entity_id in cv.ensure_list(call.data.get("entity_id", [])):
        if (entry := ent_reg.async_get(entity_id)) and entry.device_id:
            device_ids.add(entry.device_id)
    dev_reg = dr.async_get(hass)
    result: list[tuple[NukiCoordinator, int, bool]] = []
    seen: set[tuple[str, int]] = set()
    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        if not device:
            continue
        idents = [str(ident[1]) for ident in device.identifiers if ident[0] == DOMAIN]
        entry_id = getattr(device, "config_entry_id", None)
        entry_ids: set[str] = {entry_id} if entry_id else set(getattr(device, "config_entries", ()))
        for coordinator in _coordinators(hass):
            if coordinator.entry.entry_id not in entry_ids:
                continue
            devices = coordinator.data.get("devices", {}) if coordinator.data else {}
            matched = [dev_id for dev_id in devices if str(dev_id) in idents]
            via_bridge = False
            bridge_id = coordinator.info_data().get("ids", {}).get("hardwareId")
            if not matched and bridge_id is not None and str(bridge_id) in idents:
                matched = list(devices)
                via_bridge = True
            for dev_id in matched:
                key = (coordinator.entry.entry_id, dev_id)
                if key not in seen:
                    seen.add(key)
                    result.append((coordinator, dev_id, via_bridge))
    return result


def _bridge_coordinators(hass: HomeAssistant, call: ServiceCall) -> list[NukiCoordinator]:
    result: list[NukiCoordinator] = []
    for coordinator, _, _ in _resolve_targets(hass, call):
        if coordinator not in result:
            result.append(coordinator)
    if not result:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_bridge_target")
    return result


_TARGET_FIELDS: dict[Any, Any] = cv.TARGET_SERVICE_FIELDS
EXECUTE_ACTION_SCHEMA = vol.Schema(
    {
        vol.Required("action"): vol.In(ALL_ACTIONS),
        **_TARGET_FIELDS,
    }
)
DELETE_CALLBACK_SCHEMA = vol.Schema(
    {
        vol.Exclusive("command", "url"): cv.string,
        vol.Exclusive("callback", "url"): cv.string,
        **_TARGET_FIELDS,
    }
)
BRIDGE_SCHEMA = vol.Schema(_TARGET_FIELDS)
CHECKUP_SCHEMA = vol.Schema(
    {
        vol.Optional("notify", default=False): cv.boolean,
        **_TARGET_FIELDS,
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def _bridge_reboot(call: ServiceCall) -> None:
        for coordinator in _bridge_coordinators(hass, call):
            await coordinator.do_reboot()

    async def _bridge_fwupdate(call: ServiceCall) -> None:
        for coordinator in _bridge_coordinators(hass, call):
            await coordinator.do_fwupdate()

    async def _bridge_delete_callback(call: ServiceCall) -> None:
        url = call.data.get("command") or call.data.get("callback")
        if not url:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="callback_url_required")
        for coordinator in _bridge_coordinators(hass, call):
            await coordinator.do_delete_callback(url)

    async def _execute_action(call: ServiceCall) -> ServiceResponse:
        targets = _resolve_targets(hass, call)
        if not targets:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_device_target")
        action = call.data["action"]
        if action in OPEN_ACTIONS and (len(targets) > 1 or any(t[2] for t in targets)):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="open_single_device", translation_placeholders={"action": action}
            )
        results: list[JsonValueType] = []
        success = True
        for coordinator, dev_id, _ in targets:
            name = coordinator.device_data(dev_id).get("name", dev_id)
            try:
                res = await coordinator.action(dev_id, action)
                results.append({
                    "device": name, "nuki_id": dev_id, "success": True, "attempts": res.attempts,
                    "outcome": res.outcome, "verified": res.verified, "error": None,
                })
            except HomeAssistantError as err:
                if not call.return_response:
                    raise
                success = False
                results.append({
                    "device": name, "nuki_id": dev_id, "success": False,
                    "attempts": getattr(err, "attempts", 1),
                    "outcome": err.outcome if isinstance(err, NukiActionFailed) else "unknown",
                    "verified": False, "error": redact(err),
                })
        if call.return_response:
            return {"success": success, "results": results}
        return None

    async def _checkup(call: ServiceCall) -> ServiceResponse:
        targeted = any(call.data.get(key) for key in ("device_id", "entity_id", "area_id"))
        coordinators = _bridge_coordinators(hass, call) if targeted else _coordinators(hass)
        if not coordinators:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_set_up")
        reports: list[JsonValueType] = []
        statuses: list[str] = []
        for coordinator in coordinators:
            report = await coordinator.async_checkup(notify=call.data["notify"])
            statuses.append(report["status"])
            reports.append({"entry": coordinator.entry.title, **report})
        if call.return_response:
            return {"status": max(statuses, key=["ok", "warning", "problem"].index), "bridges": reports}
        return None

    hass.services.async_register(
        DOMAIN, "checkup", _checkup,
        schema=CHECKUP_SCHEMA,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
        supports_response=SupportsResponse.OPTIONAL,
    )

    # Bridge maintenance is restricted to administrators.
    async_register_admin_service(
        hass, DOMAIN, "bridge_reboot", _bridge_reboot,
        BRIDGE_SCHEMA,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
    )
    async_register_admin_service(
        hass, DOMAIN, "bridge_fwupdate", _bridge_fwupdate,
        BRIDGE_SCHEMA,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
    )
    async_register_admin_service(
        hass, DOMAIN, "bridge_delete_callback", _bridge_delete_callback,
        DELETE_CALLBACK_SCHEMA,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
    )
    hass.services.async_register(
        DOMAIN,
        "execute_action",
        _execute_action,
        schema=EXECUTE_ACTION_SCHEMA,  # type: ignore[arg-type]  # voluptuous schema, HA 2026 annotates probatio
        supports_response=SupportsResponse.OPTIONAL,
    )

    return True


# ------------------------------------------------------
#  Nuki Base Entities
# ------------------------------------------------------

def translation_key(name: str) -> str:
    """Translation key of an entity name: "Data Errors 24h" -> "data_errors_24h"."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


class NukiEntity(CoordinatorEntity[NukiCoordinator]):
    """Base entity for Nuki locks and openers.

    The entity name is translated (strings.json, entity section) and shown
    after the device name, so it follows the language of Home Assistant.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator)
        self.device_id = device_id

    # ---- ID + Name helpers -------------------------------------

    def set_id(self, prefix: str, suffix: str) -> None:
        self.id_prefix = prefix
        self.id_suffix = suffix

    def set_name(self, name: str) -> None:
        self._attr_translation_key = translation_key(name)

    @property
    def get_name(self) -> str:
        return "Nuki %s" % (self.data.get("name", self.device_id))

    @property
    def unique_id(self) -> str:
        return "nuki-%s-%s" % (self.device_id, self.id_suffix)

    # ---- Data Access --------------------------------------------

    @property
    def available(self) -> bool:
        if "nukiId" not in self.data:
            return False
        return super().available

    @property
    def data(self) -> JsonDict:
        return self.coordinator.device_data(self.device_id)

    @property
    def last_state(self) -> JsonDict:
        state: JsonDict = self.data.get("lastKnownState", {})
        return state

    @property
    def model(self) -> str:
        return self.coordinator.device_model(self.device_id)

    # ---- FIXED device_info --------------------------------------

    @property
    def device_info(self) -> DeviceInfo:
        # No via_device: linking devices to the bridge via the deprecated
        # via_device tuple stops working in HA 2027.8.
        # The registry has always stored the Nuki id as given (an int); keep it.
        return {
            "identifiers": {(DOMAIN, self.device_id)},  # type: ignore[arg-type]  # int id, see above
            "name": self.get_name,
            "manufacturer": "Nuki",
            "model": self.model,
            "sw_version": self.data.get("firmwareVersion"),
        }


# ------------------------------------------------------
#  Nuki Bridge Entity
# ------------------------------------------------------

class NukiBridge(CoordinatorEntity[NukiCoordinator]):
    """Represents the Nuki Bridge device."""

    _attr_has_entity_name = True

    def set_id(self, suffix: str) -> None:
        self.id_suffix = suffix

    def set_name(self, name: str) -> None:
        self._attr_translation_key = translation_key(name)

    @property
    def unique_id(self) -> str:
        return "nuki-bridge-%s-%s" % (self.get_id, self.id_suffix)

    @property
    def data(self) -> JsonDict:
        return self.coordinator.info_data()

    @property
    def get_id(self) -> Any:
        if not self.coordinator.api.can_bridge():
            return web_device_id(self.coordinator.entry)
        return self.data.get("ids", {}).get("hardwareId")

    @property
    def device_info(self) -> DeviceInfo:
        """Correct HA-compliant Bridge info, or the web account without a bridge."""
        if not self.coordinator.api.can_bridge():
            return DeviceInfo(
                identifiers={(DOMAIN, self.get_id)},
                name="Nuki Web",
                manufacturer="Nuki",
                model="Web API",
                entry_type=dr.DeviceEntryType.SERVICE,
            )
        model = (
            "Hardware Bridge"
            if self.data.get("bridgeType", 1) == 1
            else "Software Bridge"
        )
        versions = self.data.get("versions", {})

        return {
            "identifiers": {(DOMAIN, self.get_id)},
            "name": "Nuki Bridge",
            "manufacturer": "Nuki",
            "model": model,
            "sw_version": versions.get("firmwareVersion"),
        }


# ------------------------------------------------------
#  Advanced Opener Entity
# ------------------------------------------------------

class NukiOpenerRingSuppressionEntity(NukiEntity):

    SUP_RING = 4
    SUP_RTO = 2
    SUP_CM = 1

    _attr_entity_category = EntityCategory.CONFIG

    @property
    def doorbellSuppression(self) -> int:
        return int(self.coordinator.info_field(
            self.device_id, 0, "openerAdvancedConfig", "doorbellSuppression"
        ))

    async def update_doorbell_suppression(self, new_value: int) -> None:
        await self.coordinator.update_config(
            self.device_id,
            "openerAdvancedConfig",
            {"doorbellSuppression": new_value},
        )

