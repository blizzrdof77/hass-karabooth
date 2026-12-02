"""Verify the integration with the real Home Assistant entity lifecycle."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.components.camera import async_get_image
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.karabooth.api import (
    KaraBoothClient,
    KaraBoothPlayback,
    KaraBoothQueue,
    KaraBoothRoom,
    KaraBoothStatus,
)
from custom_components.karabooth.const import (
    CONF_ENDPOINT,
    CONF_QR_DESTINATION,
    CONF_ROOM_CODE,
    CONF_SHOW_MEDIA_DETAILS,
    CONF_TOKEN,
    DOMAIN,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

DEVICE_ID = "9d7dd87a-b925-4347-911d-6806108f6f37"
ROOM_CODE = "kitchen-01"
JOIN_URL = f"https://queue.thepropervolume.com/{ROOM_CODE}"
OVERRIDE_URL = "https://thepropervolume.com/"
JPEG = b"\xff\xd8\xff\xd9"
PNG_START = b"\x89PNG\r\n\x1a\n"


@pytest.fixture
async def setup_booth(hass: HomeAssistant):
    """Pair a fake companion and load all KaraBooth platforms."""
    status = KaraBoothStatus(
        device_id=DEVICE_ID,
        kara_booth_version="0.10.31",
        host_online=True,
        room=KaraBoothRoom(available=True, state="stopped", join_url=None, slug=None),
        queue=KaraBoothQueue(queued=3, pending=1, truncated=True),
        playback=KaraBoothPlayback(
            status="paused", title="Night Drive", artist="Test Artist", singer="Singer"
        ),
        screen_configured=False,
    )
    client = AsyncMock(spec=KaraBoothClient)
    client.async_get_status.return_value = status
    client.async_get_screen.return_value = JPEG
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENDPOINT: "http://127.0.0.1:48521", CONF_TOKEN: "a" * 43},
        unique_id=DEVICE_ID,
        title="KaraBooth",
    )
    entry.add_to_hass(hass)
    with patch("custom_components.karabooth.KaraBoothClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield client, entry, status
        assert await hass.config_entries.async_unload(entry.entry_id)


def _entity_id(hass: HomeAssistant, platform: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{DEVICE_ID}_{key}"
    )
    assert entity_id
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def test_device_and_sensor_values(hass: HomeAssistant, setup_booth) -> None:
    """Group all entities, preserve optional details, and show outage correctly."""
    client, entry, status = setup_booth
    registry = er.async_get(hass)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, DEVICE_ID), entry.entry_id
    )
    assert device is not None
    assert device.name == "KaraBooth"
    assert device.sw_version == "0.10.31"

    for platform, key, expected in [
        ("binary_sensor", "host_online", STATE_ON),
        ("binary_sensor", "queue_truncated", STATE_ON),
        ("sensor", "application_version", "0.10.31"),
        ("sensor", "room_state", "stopped"),
        ("sensor", "join_url", STATE_UNKNOWN),
        ("sensor", "queued_requests", "3"),
        ("sensor", "pending_requests", "1"),
        ("sensor", "playback_state", "paused"),
        ("media_player", "playback", "paused"),
        ("switch", "live_queue", STATE_OFF),
        ("camera", "live_queue_qr", STATE_UNAVAILABLE),
        ("camera", "singer_screen", STATE_UNAVAILABLE),
    ]:
        entity_id = _entity_id(hass, platform, key)
        assert _state(hass, entity_id) == expected
        assert registry.async_get(entity_id).device_id == device.id

    for private_key in ("song_title", "artist", "singer"):
        entity_id = _entity_id(hass, "sensor", private_key)
        assert (
            registry.async_get(entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
        assert hass.states.get(entity_id) is None

    client.async_get_status.return_value = replace(
        status, host_online=False, room=None, queue=None, playback=None
    )
    await entry.runtime_data.async_refresh()
    assert _state(hass, _entity_id(hass, "binary_sensor", "host_online")) == STATE_OFF
    assert _state(hass, _entity_id(hass, "switch", "live_queue")) == STATE_UNAVAILABLE
    assert _state(hass, _entity_id(hass, "sensor", "queued_requests")) == STATE_UNKNOWN
    assert _state(hass, _entity_id(hass, "text", "room_code")) == ""


async def test_media_player_reflects_playback_without_controls(
    hass: HomeAssistant, setup_booth
) -> None:
    """Show playback states without publishing track details by default."""
    client, entry, status = setup_booth
    entity_id = _entity_id(hass, "media_player", "playback")
    assert _state(hass, entity_id) == "paused"
    assert status.playback is not None

    for playback_state in ("playing", "idle"):
        client.async_get_status.return_value = replace(
            status, playback=replace(status.playback, status=playback_state)
        )
        await entry.runtime_data.async_refresh()
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == playback_state
        assert state.attributes["supported_features"] == 0
        assert "media_title" not in state.attributes
        assert "media_artist" not in state.attributes
        assert "singer" not in state.attributes

    client.async_get_status.return_value = replace(status, playback=None)
    await entry.runtime_data.async_refresh()
    assert _state(hass, entity_id) == STATE_UNAVAILABLE


async def test_media_player_details_are_opt_in(
    hass: HomeAssistant, setup_booth
) -> None:
    """Apply the HA option immediately and publish only track title and artist."""
    client, entry, status = setup_booth
    entity_id = _entity_id(hass, "media_player", "playback")
    hass.config_entries.async_update_entry(
        entry, options={CONF_SHOW_MEDIA_DETAILS: True}
    )
    await hass.async_block_till_done()

    playing = hass.states.get(entity_id)
    assert playing is not None
    assert playing.attributes["media_title"] == "Night Drive"
    assert playing.attributes["media_artist"] == "Test Artist"
    assert "singer" not in playing.attributes

    assert status.playback is not None
    client.async_get_status.return_value = replace(
        status, playback=replace(status.playback, status="idle")
    )
    await entry.runtime_data.async_refresh()
    idle = hass.states.get(entity_id)
    assert idle is not None
    assert "media_title" not in idle.attributes
    assert "media_artist" not in idle.attributes

    client.async_get_status.return_value = status
    await entry.runtime_data.async_refresh()
    hass.config_entries.async_update_entry(
        entry, options={CONF_SHOW_MEDIA_DETAILS: False}
    )
    await hass.async_block_till_done()
    paused = hass.states.get(entity_id)
    assert paused is not None
    assert "media_title" not in paused.attributes
    assert "media_artist" not in paused.attributes


async def test_live_queue_uses_explicit_actions(
    hass: HomeAssistant, setup_booth
) -> None:
    """Serialize actions and leave desired-state checks to the live companion."""
    client, entry, status = setup_booth
    switch_id = _entity_id(hass, "switch", "live_queue")
    start_id = _entity_id(hass, "button", "start_live_queue")
    code_id = _entity_id(hass, "text", "room_code")

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            "text", "set_value", {"entity_id": code_id, "value": "admin"}, blocking=True
        )
    assert error.value.translation_key == "invalid_room_code"

    await hass.services.async_call(
        "text", "set_value", {"entity_id": code_id, "value": ROOM_CODE}, blocking=True
    )
    assert entry.options[CONF_ROOM_CODE] == ROOM_CODE

    running = False

    async def change_room(action: str, *, slug: str | None = None) -> None:
        nonlocal running
        assert not running
        running = True
        await asyncio.sleep(0)
        room = (
            KaraBoothRoom(True, "starting", None, slug)
            if action == "start"
            else KaraBoothRoom(True, "stopping", None, None)
        )
        client.async_get_status.return_value = replace(status, room=room)
        running = False

    client.async_set_room.side_effect = change_room
    await asyncio.gather(
        hass.services.async_call(
            "switch", "turn_on", {"entity_id": switch_id}, blocking=True
        ),
        hass.services.async_call(
            "button", "press", {"entity_id": start_id}, blocking=True
        ),
    )
    assert client.async_set_room.await_args_list == [call("start", slug=ROOM_CODE)] * 2
    assert _state(hass, switch_id) == STATE_ON

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    assert client.async_set_room.await_args_list[-2:] == [call("stop")] * 2
    assert _state(hass, switch_id) == STATE_OFF


async def test_cameras_keep_qr_local_and_fetch_configured_screen(
    hass: HomeAssistant, setup_booth
) -> None:
    """Serve a PNG only during a room, and a JPEG only when sharing is configured."""
    client, entry, status = setup_booth
    qr_id = _entity_id(hass, "camera", "live_queue_qr")
    screen_id = _entity_id(hass, "camera", "singer_screen")
    url_id = _entity_id(hass, "text", "qr_destination")

    client.async_get_status.return_value = replace(
        status,
        room=KaraBoothRoom(True, "online", JOIN_URL, ROOM_CODE),
        screen_configured=True,
    )
    await entry.runtime_data.async_refresh()

    qr = await async_get_image(hass, qr_id)
    assert qr.content_type == "image/png"
    assert qr.content.startswith(PNG_START)
    assert (await async_get_image(hass, qr_id)).content == qr.content
    client.async_get_screen.assert_not_awaited()

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            "text",
            "set_value",
            {"entity_id": url_id, "value": "https://user:pass@example.com"},
            blocking=True,
        )
    assert error.value.translation_key == "invalid_qr_destination"

    await hass.services.async_call(
        "text", "set_value", {"entity_id": url_id, "value": OVERRIDE_URL}, blocking=True
    )
    assert entry.options[CONF_QR_DESTINATION] == OVERRIDE_URL
    updated = await async_get_image(hass, qr_id)
    assert updated.content.startswith(PNG_START)
    assert updated.content != qr.content
    client.async_set_room.assert_not_awaited()

    screen = await async_get_image(hass, screen_id)
    assert screen.content_type == "image/jpeg"
    assert screen.content == JPEG
    client.async_get_screen.assert_awaited_once()

    client.async_get_status.return_value = status
    await entry.runtime_data.async_refresh()
    assert _state(hass, qr_id) == STATE_UNAVAILABLE
    assert _state(hass, screen_id) == STATE_UNAVAILABLE
