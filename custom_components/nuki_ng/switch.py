from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.entity import EntityCategory

import logging

from .nuki import JsonDict, NukiConfigEntry, NukiCoordinator
from . import NukiEntity, NukiOpenerRingSuppressionEntity, async_add_new_entities
from .states import LockModes

_LOGGER = logging.getLogger(__name__)

# The coordinator already queues every bridge request, so entities need no limit of their own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: NukiConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data

    def build() -> list[Entity]:
        entities: list[Entity] = []

        for dev_id in (coordinator.data or {}).get("devices", {}):
            for auth_id in coordinator.device_data(dev_id).get("web_auth", {}):
                entities.append(AuthEntry(coordinator, dev_id, auth_id))
            if coordinator.info_field(dev_id, None, "advancedConfig", "autoLock") != None:
                entities.append(LockAutoLock(coordinator, dev_id))
            if coordinator.info_field(dev_id, None, "config", "buttonEnabled") != None:
                entities.append(LockButtonEnabled(coordinator, dev_id))            
            if coordinator.info_field(dev_id, -1, "openerAdvancedConfig", "doorbellSuppression")  >= 0:
                entities.append(OpenerRingSuppression(coordinator, dev_id))
                entities.append(OpenerRingSuppressionRTO(coordinator, dev_id))
                entities.append(OpenerRingSuppressionCM(coordinator, dev_id))
            if coordinator.is_opener(dev_id):
                entities.append(OpenerContinuousMode(coordinator, dev_id))
        return entities

    async_add_new_entities(hass, entry, async_add_entities, build)


# Nuki Web API authorization types
AUTH_KINDS = {0: "app", 1: "bridge", 2: "fob", 3: "keypad", 13: "code"}


class AuthEntry(NukiEntity, SwitchEntity):

    def __init__(self, coordinator: NukiCoordinator, device_id: int, auth_id: Any) -> None:
        super().__init__(coordinator, device_id)
        self.auth_id = auth_id
        self.set_id("switch", f"{auth_id}_auth_entry")
        # The kind of authorization picks the icon (icons.json), the name is the same for all.
        kind = AUTH_KINDS.get(self.auth_data.get("type", -1))
        self._attr_translation_key = f"auth_entry_{kind}" if kind else "auth_entry"

    @property  # type: ignore[misc]  # final in Entity; overridden so the name follows renames in the Nuki app
    def translation_placeholders(self) -> dict[str, str]:
        return {"name": str(self.auth_data.get("name", "undefined"))}

    @property
    def auth_data(self) -> JsonDict:
        auth: JsonDict = self.data.get("web_auth", {}).get(self.auth_id, {})
        return auth

    @property
    def is_on(self) -> bool:
        return self.auth_data.get("enabled") is True

    @property
    def available(self) -> bool:
        if "id" not in self.auth_data:
            return False
        return super().available

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.update_web_auth(self.device_id, self.auth_data, {"enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.update_web_auth(self.device_id, self.auth_data, {"enabled": False})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "Remote allowed": self.auth_data.get("remoteAllowed"),
            "Lock count": self.auth_data.get("lockCount"),
            "Last active date": self.auth_data.get("lastActiveDate")
        }

    @property
    def entity_registry_enabled_default(self) -> bool:
        # Re-enabling a revoked keypad code or fob is security relevant.
        return False

    _attr_entity_category = EntityCategory.CONFIG

class LockAutoLock(NukiEntity, SwitchEntity):

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id)
        self.set_id("switch", "auto_lock")
        self.set_name("Auto lock")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.info_field(self.device_id, False, "advancedConfig", "autoLock"))

    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.update_config(self.device_id, "advancedConfig", {"autoLock": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.update_config(self.device_id, "advancedConfig", {"autoLock": False})

class LockButtonEnabled(NukiEntity, SwitchEntity):
    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id)
        self.set_id("switch", "button_enabled")
        self.set_name("Button Enabled")

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.info_field(
            self.device_id, False, "config", "buttonEnabled"
        ))

    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.update_config(
            self.device_id, "config", {"buttonEnabled": True}
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.update_config(
            self.device_id, "config", {"buttonEnabled": False}
        )
        
class OpenerRingSuppressionSwitch(NukiOpenerRingSuppressionEntity, SwitchEntity):
    
    def __init__(self, coordinator: NukiCoordinator, device_id: int, suppression: int) -> None:
        super().__init__(coordinator, device_id)
        self._suppression = suppression
    
    @property
    def entity_registry_enabled_default(self) -> bool:
        return False

    @property
    def is_on(self) -> bool:
        return (self.doorbellSuppression & self._suppression) != 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.update_doorbell_suppression(self.doorbellSuppression | self._suppression)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.update_doorbell_suppression(self.doorbellSuppression & (~self._suppression))


class OpenerRingSuppression(OpenerRingSuppressionSwitch):

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, NukiOpenerRingSuppressionEntity.SUP_RING)
        self.set_id("switch", "ring_suppression")
        self.set_name("Ring suppression")


class OpenerRingSuppressionRTO(OpenerRingSuppressionSwitch):

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, NukiOpenerRingSuppressionEntity.SUP_RTO)
        self.set_id("switch", "ring_suppression_rto")
        self.set_name("Ring suppression (Ring to Open)")


class OpenerRingSuppressionCM(OpenerRingSuppressionSwitch):

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, NukiOpenerRingSuppressionEntity.SUP_CM)
        self.set_id("switch", "ring_suppression_cm")
        self.set_name("Ring suppression (Continuous Mode)")


class OpenerContinuousMode(NukiEntity, SwitchEntity):

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id)
        self.set_id("switch", "continuous_mode")
        self.set_name("Continuous Mode")

    @property
    def entity_registry_enabled_default(self) -> bool:
        # Continuous mode opens the door for everybody who rings. As a switch
        # it could be turned on by scenes, groups or voice assistants without
        # the PIN protection of the lock entity, so it is opt-in.
        return False

    @property
    def is_on(self) -> bool:
        return LockModes.parse(self.last_state.get("mode")) == LockModes.CONTINUOUS_MODE

    _attr_entity_category = EntityCategory.CONFIG

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.action(self.device_id, "activate_continuous_mode")

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.action(self.device_id, "deactivate_continuous_mode")
