"""Provide still images of the Live Queue QR and the shared Singer Display."""

from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING

import qrcode
from homeassistant.components.camera import Camera
from qrcode.image.pure import PyPNGImage

from .api import KaraBoothError, valid_room_code
from .const import CONF_QR_DESTINATION
from .entity import (
    PUBLIC_ROOM_ORIGIN,
    QR_ROOM_STATES,
    KaraBoothEntity,
    valid_qr_destination,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from . import KaraBoothConfigEntry


def _qr_png(destination: str) -> bytes:
    """Render a scannable QR with a four-module quiet zone."""
    image = qrcode.make(destination, image_factory=PyPNGImage, box_size=10, border=4)
    output = BytesIO()
    image.save(output)
    return output.getvalue()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KaraBoothConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the independent QR and Singer Display cameras."""
    async_add_entities(
        [KaraBoothLiveQueueCamera(entry), KaraBoothSingerScreenCamera(entry)]
    )


class _KaraBoothCamera(KaraBoothEntity, Camera):
    """Share Home Assistant device metadata and initialize camera proxy support."""

    def __init__(self, entry: KaraBoothConfigEntry, key: str) -> None:
        """Initialize the camera and coordinator entity."""
        Camera.__init__(self)
        super().__init__(entry, key)


class KaraBoothLiveQueueCamera(_KaraBoothCamera):
    """Render an image only for an active Live Queue."""

    def __init__(self, entry: KaraBoothConfigEntry) -> None:
        """Prepare the QR camera and its single-frame cache."""
        super().__init__(entry, "live_queue_qr")
        self.content_type = "image/png"
        self._cached: tuple[str, bytes] | None = None

    def _destination(self) -> str | None:
        """Pick the validated override or the host's actual join URL."""
        data = self.coordinator.data
        room = data.room
        if not data.host_online or not room or room.state not in QR_ROOM_STATES:
            return None

        override = self._entry.options.get(CONF_QR_DESTINATION, "")
        if isinstance(override, str) and valid_qr_destination(override):
            return override
        if room.slug and valid_room_code(room.slug):
            expected = f"{PUBLIC_ROOM_ORIGIN}/{room.slug}"
            if room.join_url == expected:
                return expected
        return None

    @property
    def available(self) -> bool:
        """Require an active room and a usable destination."""
        return super().available and self._destination() is not None

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a cached or newly generated QR image."""
        url = self._destination() if super().available else None
        if url is None:
            self._cached = None
            return None
        if self._cached and self._cached[0] == url:
            return self._cached[1]

        image = await self.hass.async_add_executor_job(_qr_png, url)
        if not super().available or self._destination() != url:
            return None
        self._cached = (url, image)
        return image


class KaraBoothSingerScreenCamera(_KaraBoothCamera):
    """Fetch a still from an explicitly configured private Singer Display."""

    def __init__(self, entry: KaraBoothConfigEntry) -> None:
        """Set the Singer Display camera identity."""
        super().__init__(entry, "singer_screen")

    @property
    def available(self) -> bool:
        """Require a live host and the companion's screen configuration."""
        data = self.coordinator.data
        return super().available and data.host_online and data.screen_configured

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Request a fresh JPEG through the authenticated companion."""
        if not self.available:
            return None
        try:
            image = await self.coordinator.client.async_get_screen()
        except KaraBoothError:
            return None
        return image if self.available else None
