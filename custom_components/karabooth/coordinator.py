"""Shared state updates for the KaraBooth device."""

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import KaraBoothAuthError, KaraBoothClient, KaraBoothError, KaraBoothStatus
from .const import DOMAIN, NAME, UPDATE_INTERVAL

if TYPE_CHECKING:
    from . import KaraBoothConfigEntry

_LOGGER = logging.getLogger(__name__)


class KaraBoothCoordinator(DataUpdateCoordinator[KaraBoothStatus]):
    """Poll once for all entities and check the paired bridge identity."""

    config_entry: KaraBoothConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: KaraBoothConfigEntry, client: KaraBoothClient
    ) -> None:
        """Create a coordinator bound to this config entry."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=NAME,
            update_interval=UPDATE_INTERVAL,
            always_update=False,
        )
        self.client = client
        self.room_action_lock = asyncio.Lock()

    async def _async_update_data(self) -> KaraBoothStatus:
        try:
            status = await self.client.async_get_status()
        except KaraBoothAuthError:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_token"
            ) from None
        except KaraBoothError:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="update_failed"
            ) from None
        if status.device_id != self.config_entry.unique_id:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="bridge_identity_changed"
            )
        return status
