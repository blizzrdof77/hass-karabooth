"""Shared device identity and Live Queue controls."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import KaraBoothError, valid_room_code
from .const import CONF_ROOM_CODE, DOMAIN

if TYPE_CHECKING:
    from . import KaraBoothConfigEntry
    from .coordinator import KaraBoothCoordinator

ACTIVE_ROOM_STATES = frozenset({"starting", "online", "reconnecting"})
QR_ROOM_STATES = frozenset({"online", "reconnecting"})
MAX_TEXT_LENGTH = 255
PUBLIC_ROOM_ORIGIN = "https://queue.thepropervolume.com"


def valid_qr_destination(value: str) -> bool:
    """Accept an HTTPS browser destination without embedded credentials."""
    if not value or len(value) > MAX_TEXT_LENGTH or "\\" in value:
        return False
    if any(character.isspace() or not character.isprintable() for character in value):
        return False

    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.port != 0
        )
    except ValueError:
        return False


class KaraBoothEntity(CoordinatorEntity["KaraBoothCoordinator"]):
    """Attach entities to one device per companion installation."""

    _attr_has_entity_name = True

    def __init__(self, entry: KaraBoothConfigEntry, key: str) -> None:
        """Use the companion identity across reloads and connection changes."""
        super().__init__(entry.runtime_data, context=key)
        self._entry = entry
        self._device_id = self.coordinator.data.device_id
        self._attr_translation_key = key
        self._attr_unique_id = f"{self._device_id}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Group all platforms on the same KaraBooth device."""
        info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=self._entry.title,
            manufacturer="The Proper Volume",
            model="KaraBooth",
        )
        if version := self.coordinator.data.kara_booth_version:
            info["sw_version"] = version
        return info


def room_available(coordinator: KaraBoothCoordinator) -> bool:
    """Return whether the host can accept a Live Queue command."""
    data = coordinator.data
    return bool(
        coordinator.last_update_success
        and data.host_online
        and data.room is not None
        and data.room.available
    )


async def async_change_room(entry: KaraBoothConfigEntry, *, start: bool) -> None:
    """Request explicit start or stop and refresh the observed host state."""
    coordinator = entry.runtime_data
    async with coordinator.room_action_lock:
        if not room_available(coordinator):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="room_control_unavailable"
            )

        try:
            if start:
                room_code = entry.options.get(CONF_ROOM_CODE, "")
                if room_code and (
                    not isinstance(room_code, str) or not valid_room_code(room_code)
                ):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="invalid_room_code"
                    )
                await coordinator.client.async_set_room("start", slug=room_code or None)
            else:
                await coordinator.client.async_set_room("stop")
        except KaraBoothError:
            await coordinator.async_refresh()
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="room_action_failed"
            ) from None
        await coordinator.async_refresh()
