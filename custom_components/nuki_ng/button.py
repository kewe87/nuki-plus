from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.helpers.entity import EntityCategory

import logging

from .nuki import NukiConfigEntry, NukiCoordinator
from . import NukiBridge, async_add_new_entities

_LOGGER = logging.getLogger(__name__)

# The coordinator already queues every bridge request, so entities need no limit of their own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: NukiConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data

    def build() -> list[Entity]:
        entities: list[Entity] = []

        entities.append(NukiCheckupButton(coordinator))
        if coordinator.api.can_bridge():
            entities.append(NukiBridgeRestartButton(coordinator))
            entities.append(NukiBridgeFWUpdateButton(coordinator))
        return entities

    async_add_new_entities(hass, entry, async_add_entities, build)

class NukiBridgeRestartButton(NukiBridge, ButtonEntity):
    """Defines a Bridge restart button."""

    def __init__(self, coordinator: NukiCoordinator) -> None:
        super().__init__(coordinator)
        self.set_id("reboot")
        self.set_name("Reboot")
        self._attr_device_class = ButtonDeviceClass.RESTART
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        await self.coordinator.do_reboot()

class NukiBridgeFWUpdateButton(NukiBridge, ButtonEntity):
    """Defines a Bridge update button."""

    def __init__(self, coordinator: NukiCoordinator) -> None:
        super().__init__(coordinator)
        self.set_id("fw_update")
        self.set_name("Firmware Update")
        self._attr_device_class = ButtonDeviceClass.UPDATE
        self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        await self.coordinator.do_fwupdate()


class NukiCheckupButton(NukiBridge, ButtonEntity):
    """Runs every check and shows the result as a notification."""

    def __init__(self, coordinator: NukiCoordinator) -> None:
        super().__init__(coordinator)
        self.set_id("checkup")
        self.set_name("Check-up")
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self.coordinator.async_checkup(notify=True)
