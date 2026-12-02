"""Explicit KaraBooth actions for dashboards and automations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory

from .entity import KaraBoothEntity, async_change_room, room_available

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add refresh and Live Queue action buttons."""
    async_add_entities(
        [
            KaraBoothRefreshButton(entry),
            KaraBoothRoomButton(entry, start=True),
            KaraBoothRoomButton(entry, start=False),
        ]
    )


class KaraBoothRefreshButton(KaraBoothEntity, ButtonEntity):
    """Request an immediate snapshot, including during a connection outage."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: KaraBoothConfigEntry) -> None:
        """Set the refresh entity identity."""
        super().__init__(entry, "refresh")

    @property
    def available(self) -> bool:
        """Allow an operator to retry while sensors are unavailable."""
        return True

    async def async_press(self) -> None:
        """Request a coordinator update."""
        await self.coordinator.async_request_refresh()


class KaraBoothRoomButton(KaraBoothEntity, ButtonEntity):
    """Start or stop Live Queue without toggling it."""

    def __init__(self, entry: KaraBoothConfigEntry, *, start: bool) -> None:
        """Set the desired end state and the corresponding identity."""
        super().__init__(entry, "start_live_queue" if start else "stop_live_queue")
        self._start = start

    @property
    def available(self) -> bool:
        """Require a reachable host with Live Queue support."""
        return room_available(self.coordinator)

    async def async_press(self) -> None:
        """Request the configured room action."""
        await async_change_room(self._entry, start=self._start)
