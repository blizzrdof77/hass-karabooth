"""Home Assistant integration for KaraBooth."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import KaraBoothClient
from .const import (
    CONF_CONTROL_KEY,
    CONF_ENDPOINT,
    CONF_TOKEN,
    CONF_TRANSPORT,
    DOMAIN,
    PLATFORMS,
    TRANSPORT_MQTT,
)
from .coordinator import KaraBoothCoordinator

type KaraBoothConfigEntry = ConfigEntry[KaraBoothCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: KaraBoothConfigEntry) -> bool:
    """Connect to the bridge and add its entities."""
    if entry.data.get(CONF_TRANSPORT) == TRANSPORT_MQTT:
        return await _async_setup_mqtt(hass, entry)

    client = KaraBoothClient(
        async_get_clientsession(hass), entry.data[CONF_ENDPOINT], entry.data[CONF_TOKEN]
    )
    coordinator = KaraBoothCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_setup_mqtt(hass: HomeAssistant, entry: KaraBoothConfigEntry) -> bool:
    # Import the optional HA MQTT integration only for an MQTT connection.
    from .mqtt_transport import KaraBoothMqttClient, KaraBoothMqttNotConfigured

    camera = (
        KaraBoothClient(
            async_get_clientsession(hass),
            entry.data[CONF_ENDPOINT],
            entry.data[CONF_TOKEN],
        )
        if CONF_ENDPOINT in entry.data
        else None
    )
    assert entry.unique_id is not None
    client = KaraBoothMqttClient(
        hass, entry.unique_id, camera, control_key=entry.options.get(CONF_CONTROL_KEY)
    )
    try:
        await client.async_start()
    except KaraBoothMqttNotConfigured:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="mqtt_not_configured"
        ) from None
    ready = False
    try:
        coordinator = KaraBoothCoordinator(
            hass, entry, client, client.async_request_status
        )
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = coordinator
        client.async_set_listener(coordinator.async_set_updated_data)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        entry.async_on_unload(client.async_close)
        ready = True
        return True
    finally:
        if not ready:
            client.async_close()


async def async_unload_entry(hass: HomeAssistant, entry: KaraBoothConfigEntry) -> bool:
    """Remove the entities and stop polling."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
