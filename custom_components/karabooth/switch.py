"""Toggle Live Queue with explicit host commands."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.switch import SwitchEntity

from .entity import (
    ACTIVE_ROOM_STATES,
    KaraBoothEntity,
    async_change_room,
    room_available,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the Live Queue switch."""
    async_add_entities([KaraBoothLiveQueueSwitch(entry)])


class KaraBoothLiveQueueSwitch(KaraBoothEntity, SwitchEntity):
    """Represent an active or starting Live Queue room."""

    def __init__(self, entry: KaraBoothConfigEntry) -> None:
        """Set the Live Queue entity identity."""
        super().__init__(entry, "live_queue")

    @property
    def available(self) -> bool:
        """Require a reachable host with Live Queue support."""
        return room_available(self.coordinator)

    @property
    def is_on(self) -> bool:
        """Reflect host state after each refresh."""
        room = self.coordinator.data.room
        return room is not None and room.state in ACTIVE_ROOM_STATES

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Start Live Queue with the optional room code."""
        await async_change_room(self._entry, start=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop Live Queue."""
        await async_change_room(self._entry, start=False)
