"""Read-only playback status for the KaraBooth device."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.media_player import MediaPlayerEntity, MediaPlayerState

from .const import CONF_SHOW_MEDIA_DETAILS
from .entity import KaraBoothEntity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry
    from .api import KaraBoothPlayback


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a read-only media player."""
    async_add_entities([KaraBoothMediaPlayer(entry)])


class KaraBoothMediaPlayer(KaraBoothEntity, MediaPlayerEntity):
    """Represent the current performance without advertising unsupported controls."""

    def __init__(self, entry: KaraBoothConfigEntry) -> None:
        """Link the media player to its paired KaraBooth device."""
        super().__init__(entry, "playback")

    async def async_added_to_hass(self) -> None:
        """Update visible metadata promptly when an operator changes the opt-in."""
        await super().async_added_to_hass()
        self.async_on_remove(self._entry.add_update_listener(self._async_entry_updated))

    async def _async_entry_updated(
        self, _hass: HomeAssistant, _entry: ConfigEntry
    ) -> None:
        """Rewrite media player attributes from current config options."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Require a playback status from a running host."""
        data = self.coordinator.data
        return super().available and data.host_online and data.playback is not None

    @property
    def state(self) -> MediaPlayerState | None:
        """Return the observed playback state."""
        playback = self.coordinator.data.playback
        return (
            MediaPlayerState(playback.status) if playback and self.available else None
        )

    @property
    def _visible_track(self) -> KaraBoothPlayback | None:
        if self._entry.options.get(CONF_SHOW_MEDIA_DETAILS) is True and self.available:
            playback = self.coordinator.data.playback
            if playback and playback.status != "idle":
                return playback
        return None

    @property
    def media_title(self) -> str | None:
        """Return the optional current title."""
        return track.title if (track := self._visible_track) else None

    @property
    def media_artist(self) -> str | None:
        """Return the optional current artist."""
        return track.artist if (track := self._visible_track) else None
