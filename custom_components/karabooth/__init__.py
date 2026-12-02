"""Home Assistant integration for KaraBooth."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import KaraBoothClient
from .const import CONF_ENDPOINT, CONF_TOKEN, PLATFORMS
from .coordinator import KaraBoothCoordinator

type KaraBoothConfigEntry = ConfigEntry[KaraBoothCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: KaraBoothConfigEntry) -> bool:
    """Connect to the bridge and add its entities."""
    client = KaraBoothClient(
        async_get_clientsession(hass), entry.data[CONF_ENDPOINT], entry.data[CONF_TOKEN]
    )
    coordinator = KaraBoothCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KaraBoothConfigEntry) -> bool:
    """Remove the entities and stop polling."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
