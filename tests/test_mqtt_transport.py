"""Test KaraBooth against Home Assistant's MQTT subscriptions and publisher."""

import asyncio
import hmac
import json
from time import time
from uuid import UUID

import pytest
from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant.common import async_fire_mqtt_message

from custom_components.karabooth.api import KaraBoothActionError
from custom_components.karabooth.mqtt_transport import KaraBoothMqttClient

DEVICE = "0df0bafc-92ee-4f54-82ed-cdb628370bbd"
TOPIC = f"karabooth/v1/{DEVICE}/"


@pytest.fixture
async def mqtt_broker(hass: HomeAssistant, mqtt_mock):
    """Unload the real MQTT component to cancel its fixture-side timer."""
    try:
        yield mqtt_mock
    finally:
        # The mocked Paho socket never reports a disconnect.
        client = mqtt_mock.return_value
        client.connected = mqtt_mock.connected = False
        mqtt_entry = hass.config_entries.async_entries(mqtt.DOMAIN)[0]
        await hass.config_entries.async_unload(mqtt_entry.entry_id)
        if timer := client._misc_timer:
            timer.cancel()


def wire_status(
    published_at: float, *, desktop_online: bool = True, control_key_required: bool = False
) -> str:
    """Publish only the explicit bridge projection."""
    return json.dumps(
        {
            "api_version": 1,
            "device_id": DEVICE,
            "kara_booth_version": "0.10.31" if desktop_online else None,
            "host_online": desktop_online,
            "room": {
                "available": True,
                "state": "online",
                "slug": "demo-room",
                "join_url": "https://queue.thepropervolume.com/demo-room",
            }
            if desktop_online
            else None,
            "queue": {"queued": 4, "pending": 2, "truncated": False}
            if desktop_online
            else None,
            "playback": None,
            "screen_configured": True,
            "control_key_required": control_key_required,
            "published_at": published_at,
        }
    )


async def test_available_heartbeat_offline_and_subscription_cleanup(
    hass: HomeAssistant, mqtt_broker
) -> None:
    """Ignore stale retained data and withdraw live state on LWT or broker loss."""
    client = KaraBoothMqttClient(hass, DEVICE)
    updates = []
    await client.async_start()
    client.async_set_listener(updates.append)
    await hass.async_block_till_done()
    try:
        async_fire_mqtt_message(hass, TOPIC + "availability", "online", 1, True)
        async_fire_mqtt_message(
            hass, TOPIC + "status", wire_status(time() - 50), 1, True
        )
        assert not (await client.async_get_status()).host_online
        async_fire_mqtt_message(hass, TOPIC + "status", wire_status(time()), 1)
        fresh = await client.async_pair()
        assert fresh.host_online
        assert fresh.queue.queued == 4
        assert not fresh.screen_configured
        assert await client.async_get_screen() is None
        async_fire_mqtt_message(hass, TOPIC + "availability", "offline", 1)
        assert not updates[-1].host_online
        async_fire_mqtt_message(hass, TOPIC + "availability", "online", 1)
        async_fire_mqtt_message(
            hass, TOPIC + "status", wire_status(time(), desktop_online=False), 1
        )
        assert (await client.async_pair()).host_online is False
        async_fire_mqtt_message(hass, TOPIC + "status", wire_status(time()), 1)
        assert updates[-1].host_online
        async_dispatcher_send(hass, mqtt.MQTT_CONNECTION_STATE, False)
        await hass.async_block_till_done()
        assert not updates[-1].host_online
        async_dispatcher_send(hass, mqtt.MQTT_CONNECTION_STATE, True)
        await hass.async_block_till_done()
        assert not (await client.async_get_status()).host_online
        async_fire_mqtt_message(hass, TOPIC + "status", wire_status(time()), 1)
        async_fire_mqtt_message(hass, TOPIC + "availability", "online", 1)
        assert updates[-1].host_online
    finally:
        client.async_close()
    count = len(updates)
    async_fire_mqtt_message(hass, TOPIC + "availability", "offline", 1)
    assert len(updates) == count


async def test_correlated_nonretained_commands_and_optional_refresh(
    hass: HomeAssistant, mqtt_broker
) -> None:
    """Do not acknowledge retained, uncorrelated or rejected commands."""
    client = KaraBoothMqttClient(hass, DEVICE)
    await client.async_start()
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, TOPIC + "availability", "online", 1)
    async_fire_mqtt_message(hass, TOPIC + "status", wire_status(time()), 1)
    task = asyncio.create_task(client.async_set_room("start", "demo-room"))
    try:
        await hass.async_block_till_done()
        sent_args = mqtt_broker.async_publish.call_args.args
        assert sent_args[0] == TOPIC + "room/command"
        assert sent_args[2:] == (1, False)
        command = json.loads(sent_args[1])
        request_id = command["request_id"]
        assert UUID(request_id).version == 4
        assert abs(command["sent_at"] - time()) < 2
        assert command["action"] == "start"
        assert command["slug"] == "demo-room"
        assert set(command) == {"request_id", "sent_at", "action", "slug"}
        reply = json.dumps({"request_id": request_id, "accepted": True})
        async_fire_mqtt_message(hass, TOPIC + "room/reply", reply, 1, True)
        async_fire_mqtt_message(
            hass, TOPIC + "room/reply", '{"request_id":"unrelated","accepted":true}', 1
        )
        await hass.async_block_till_done()
        assert not task.done()
        async_fire_mqtt_message(hass, TOPIC + "room/reply", reply, 1)
        await task
        await client.async_request_status()
        assert mqtt_broker.async_publish.call_args.args == (
            TOPIC + "request/status",
            "{}",
            1,
            False,
        )
        async_fire_mqtt_message(hass, TOPIC + "availability", "offline", 1)
        with pytest.raises(KaraBoothActionError):
            await client.async_set_room("stop")
    finally:
        client.async_close()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)


async def test_native_mqtt_requires_key_and_verifies_signed_replies(
    hass: HomeAssistant, mqtt_broker
) -> None:
    """Native publishers keep status available and verify scoped command receipts."""
    key = "k" * 43
    reader = KaraBoothMqttClient(hass, DEVICE)
    controller = KaraBoothMqttClient(hass, DEVICE, control_key=key)
    await reader.async_start()
    await controller.async_start()
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, TOPIC + "availability", "online", 1)
    async_fire_mqtt_message(
        hass, TOPIC + "status", wire_status(time(), control_key_required=True), 1
    )

    task = None
    try:
        read_status = await reader.async_get_status()
        assert read_status.host_online and read_status.room and not read_status.room.available
        with pytest.raises(KaraBoothActionError):
            await reader.async_set_room("stop")
        mqtt_broker.async_publish.assert_not_called()

        task = asyncio.create_task(controller.async_set_room("stop"))
        await hass.async_block_till_done()
        topic, body, qos, retain = mqtt_broker.async_publish.call_args.args
        assert (topic, qos, retain) == (TOPIC + "room/command", 1, False)
        command = json.loads(body)
        request_id = command["request_id"]
        sent_at = command["sent_at"]
        assert type(sent_at) is int
        signed_command = f'["{DEVICE}","{request_id}",{sent_at},"stop",null]'
        assert command["signature"] == hmac.digest(
            key.encode(), signed_command.encode(), "sha256"
        ).hex()

        receipt = {"request_id": request_id, "accepted": True}
        async_fire_mqtt_message(hass, TOPIC + "room/reply", json.dumps(receipt), 1)
        receipt["signature"] = "0" * 64
        async_fire_mqtt_message(hass, TOPIC + "room/reply", json.dumps(receipt), 1)
        await hass.async_block_till_done()
        assert not task.done()
        signed_reply = f'["{DEVICE}","{request_id}",null]'
        receipt["signature"] = hmac.digest(key.encode(), signed_reply.encode(), "sha256").hex()
        async_fire_mqtt_message(hass, TOPIC + "room/reply", json.dumps(receipt), 1)
        await task
    finally:
        reader.async_close()
        controller.async_close()
        if task and not task.done():
            await asyncio.gather(task, return_exceptions=True)
