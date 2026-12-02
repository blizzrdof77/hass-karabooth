"""Local room and QR controls for Home Assistant."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.components.text import TextEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import ServiceValidationError

from .api import valid_room_code
from .const import CONF_QR_DESTINATION, CONF_ROOM_CODE, DOMAIN
from .entity import MAX_TEXT_LENGTH, KaraBoothEntity, valid_qr_destination

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the room code and QR destination controls."""
    async_add_entities(
        [
            KaraBoothPreferenceText(entry, CONF_ROOM_CODE, 48, valid_room_code),
            KaraBoothPreferenceText(
                entry, CONF_QR_DESTINATION, MAX_TEXT_LENGTH, valid_qr_destination
            ),
        ]
    )


class KaraBoothPreferenceText(KaraBoothEntity, TextEntity):
    """Store a local preference used by Home Assistant entities."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        entry: KaraBoothConfigEntry,
        key: str,
        max_length: int,
        valid: Callable[[str], bool],
    ) -> None:
        """Set the corresponding option key, length and validator."""
        super().__init__(entry, key)
        self._key = key
        self._valid = valid
        self._attr_native_max = max_length

    @property
    def available(self) -> bool:
        """Allow local edits while the host is offline."""
        return True

    @property
    def native_value(self) -> str:
        """Return the persisted local value."""
        value = self._entry.options.get(self._key, "")
        return value if isinstance(value, str) and self._valid(value) else ""

    async def async_set_value(self, value: str) -> None:
        """Validate and persist the local value. An empty value resets it."""
        if value and not self._valid(value):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key=f"invalid_{self._key}"
            )

        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, self._key: value}
        )
        self.coordinator.async_update_listeners()
