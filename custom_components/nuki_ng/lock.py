from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
import logging

from homeassistant.components.lock import LockEntity, LockEntityFeature

from .nuki import NukiConfigEntry, NukiCoordinator
from . import NukiEntity, async_add_new_entities
from .states import LockModes, LockStates

_LOGGER = logging.getLogger(__name__)

# The coordinator already queues every bridge request, so entities need no limit of their own.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: NukiConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data

    def build() -> list[Entity]:
        return [Lock(coordinator, dev_id) for dev_id in (coordinator.data or {}).get("devices", {})]

    async_add_new_entities(hass, entry, async_add_entities, build)


class Lock(NukiEntity, LockEntity):
    _attr_supported_features = LockEntityFeature.OPEN

    def __init__(self, coordinator: NukiCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id)
        self.set_id("lock", "lock")
        self.set_name("Lock")

    @property
    def _state(self) -> LockStates | None:
        return LockStates.parse(self.last_state.get("state"))

    @property
    def _mode(self) -> LockModes | None:
        return LockModes.parse(self.last_state.get("mode", LockModes.DOOR_MODE.value))

    @property
    def is_locked(self) -> bool | None:
        state = self._state
        if state is None or state == LockStates.UNDEFINED:
            return None
        return state == LockStates.LOCKED and self._mode != LockModes.CONTINUOUS_MODE

    @property
    def is_locking(self) -> bool:
        return self._state == LockStates.LOCKING

    @property
    def is_unlocking(self) -> bool:
        return self._state == LockStates.UNLOCKING

    @property
    def is_open(self) -> bool:
        # Smart lock: unlatched, opener: door buzzer active.
        return self._state == LockStates.UNLATCHED

    @property
    def is_opening(self) -> bool:
        return self._state == LockStates.UNLATCHING

    @property
    def is_jammed(self) -> bool:
        return self._state == LockStates.MOTOR_BLOCKED

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock; for the opener this also disables continuous mode."""
        if self.coordinator.is_opener(self.device_id) and self._mode == LockModes.CONTINUOUS_MODE:
            await self.coordinator.action(self.device_id, "deactivate_continuous_mode")
        await self.coordinator.action(self.device_id, "lock")

    async def async_unlock(self, **kwargs: Any) -> None:
        await self.coordinator.action(self.device_id, "unlock")

    async def async_open(self, **kwargs: Any) -> None:
        await self.coordinator.action(self.device_id, "open")
