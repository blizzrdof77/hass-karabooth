"""Exercise the desktop MQTT adapter against an isolated, authenticated broker."""

import asyncio
import json
import shutil
import socket
import subprocess
import time
from collections import deque
from contextlib import contextmanager
from threading import Condition, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from paho.mqtt import client as mqtt

from bridge.karabooth_mqtt import MQTTBridge


class LiveBooth:
    def __init__(self, device_id, name=None):
        self.device_id = device_id
        self.name = name
        self.actions = []
        self.active = False

    def status(self):
        slug = "karaoke-night" if self.active else None
        return {
            "api_version": 1,
            "device_id": self.device_id,
            "deviceName": self.name,
            "kara_booth_version": "0.10.31",
            "host_online": True,
            "room": {
                "available": True,
                "state": "online" if self.active else "stopped",
                "join_url": f"https://queue.thepropervolume.com/{slug}"
                if slug
                else None,
                "slug": slug,
            },
            "queue": {"queued": 2, "pending": 0, "truncated": False},
            "playback": {
                "status": "playing",
                "title": "Song",
                "artist": "Artist",
                "singer": "Singer",
            },
            "screen_configured": False,
        }

    def apply_room_request(self, body):
        self.actions.append(body)
        self.active = body["action"] == "start"


def command(request_id=None, *, action="start", sent_at=None):
    return {
        "request_id": request_id or str(uuid4()),
        "sent_at": time.time() if sent_at is None else sent_at,
        "action": action,
    }


@contextmanager
def broker(path, prefix, *, scoped=True):
    server = shutil.which("mosquitto")
    passwd = shutil.which("mosquitto_passwd")
    openssl = shutil.which("openssl")
    if not all((server, passwd, openssl)):
        pytest.skip("Local Mosquitto and OpenSSL executables are required.")
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        port = available.getsockname()[1]

    password_file = path / "passwd"
    for user, create in (("booth", ["-c"]), ("ha", [])):
        subprocess.run(
            [
                passwd,
                *create,
                "-b",
                str(password_file),
                user,
                "synthetic-fixture",
            ],
            check=True,
            capture_output=True,
        )
    acl = path / "acl"
    acl.write_text(f"""
user booth
topic write {prefix}/availability
topic write {prefix}/status
topic write {prefix}/room/reply
topic read {prefix}/request/status
topic read {prefix}/room/command
user ha
topic read {prefix}/availability
topic read {prefix}/status
topic read {prefix}/room/reply
topic write {prefix}/request/status
topic write {prefix}/room/command
""")
    key, cert = path / "key.pem", path / "cert.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )
    config = path / "broker.conf"
    acl_setting = f"acl_file {acl}" if scoped else ""
    config.write_text(f"""
listener {port} 127.0.0.1
allow_anonymous false
password_file {password_file}
{acl_setting}
persistence false
certfile {cert}
keyfile {key}
""")
    proc = subprocess.Popen([server, "-c", str(config)], stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                msg = proc.stderr.read().decode()
                pytest.fail(f"Disposable broker failed to start: {msg}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)
        else:
            pytest.fail("Disposable broker did not open a port.")
        yield port, cert
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.communicate(timeout=5)


@contextmanager
def observer(port, cert, prefix):
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
    client.username_pw_set("ha", "synthetic-fixture")
    client.tls_set(ca_certs=str(cert))
    subscribed = Event()
    received, changed = deque(), Condition()

    def on_connect(client, _userdata, _flags, reason, _properties):
        if not reason.is_failure:
            client.subscribe(
                [
                    (f"{prefix}/availability", 1),
                    (f"{prefix}/status", 1),
                    (f"{prefix}/room/reply", 1),
                ]
            )

    def on_message(_client, _userdata, message):
        with changed:
            received.append(
                (
                    message.topic.removeprefix(f"{prefix}/"),
                    message.payload,
                    message.retain,
                )
            )
            changed.notify_all()

    def wait_for(topic, match=lambda _data: True):
        deadline = time.monotonic() + 6
        with changed:
            while True:
                for item in received:
                    if item[0] == topic and match(item[1]):
                        received.remove(item)
                        return item[1], item[2]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    pytest.fail(
                        f"Unexpected deadline while waiting for MQTT topic {topic}"
                    )
                changed.wait(timeout=remaining)

    client.on_connect = on_connect
    client.on_subscribe = lambda *_args: subscribed.set()
    client.on_message = on_message
    client.connect("127.0.0.1", port, 15)
    client.loop_start()
    try:
        assert subscribed.wait(5)
        yield client, wait_for
    finally:
        client.disconnect()
        client.loop_stop()


def publish(client, prefix, path, payload, *, retain=False):
    info = client.publish(f"{prefix}/{path}", json.dumps(payload), qos=1, retain=retain)
    info.wait_for_publish(5)
    assert info.is_published()


@pytest.mark.enable_socket
def test_mqtt_status_room_writes_and_reconnect_safety(tmp_path):
    device_id = str(uuid4())
    prefix = f"karabooth/v1/{device_id}"
    booth = LiveBooth(device_id)
    with (
        broker(tmp_path, prefix) as (port, cert),
        observer(port, cert, prefix) as (ha, wait_for),
    ):
        # A retained write may be left by an automation long before a bridge connects.
        publish(ha, prefix, "room/command", command(), retain=True)
        with MQTTBridge(
            booth,
            device_id,
            host="127.0.0.1",
            port=port,
            username="booth",
            password="synthetic-fixture",
            ca_file=cert,
            plain=False,
            share_playback_details=False,
        ):
            wait_for("availability", lambda payload: payload == b"online")
            payload, _ = wait_for("status")
            status = json.loads(payload)
            assert status["device_id"] == device_id
            assert 0 <= time.time() - status["published_at"] < 5
            assert status["playback"] == {
                "status": "playing",
                "title": None,
                "artist": None,
                "singer": None,
            }
            assert not booth.actions

            # A live retained publish can also arrive while Booth is subscribed.
            publish(ha, prefix, "room/command", command(), retain=True)
            fresh = command()
            publish(ha, prefix, "room/command", fresh)
            reply, retained = wait_for("room/reply")
            assert not retained
            assert json.loads(reply) == {
                "request_id": fresh["request_id"],
                "accepted": True,
            }
            assert booth.actions == [{"action": "start"}]
            wait_for(
                "status", lambda data: json.loads(data)["room"]["state"] == "online"
            )

            publish(ha, prefix, "room/command", fresh)
            assert json.loads(wait_for("room/reply")[0])["accepted"]
            assert booth.actions == [{"action": "start"}]

            changed = {**fresh, "action": "stop"}
            publish(ha, prefix, "room/command", changed)
            assert json.loads(wait_for("room/reply")[0])["accepted"] is False
            aged = command(action="stop", sent_at=time.time() - 30)
            publish(ha, prefix, "room/command", aged)
            assert json.loads(wait_for("room/reply")[0]) == {
                "request_id": aged["request_id"],
                "accepted": False,
                "error": "invalid-request",
            }
            assert booth.actions == [{"action": "start"}]

            stop = command(action="stop")
            publish(ha, prefix, "room/command", stop)
            assert json.loads(wait_for("room/reply")[0])["accepted"]
            assert booth.actions == [{"action": "start"}, {"action": "stop"}]
            wait_for(
                "status", lambda data: json.loads(data)["room"]["state"] == "stopped"
            )
        wait_for("availability", lambda payload: payload == b"offline")
        wait_for("status", lambda payload: payload == b"")


@pytest.mark.enable_socket
def test_mqtt_read_only_masks_room_controls_and_ignores_writes(tmp_path, monkeypatch):
    device_id = str(uuid4())
    prefix = f"karabooth/v1/{device_id}"
    booth = LiveBooth(device_id)
    booth.active = True
    with (
        broker(tmp_path, prefix, scoped=False) as (port, cert),
        observer(port, cert, prefix) as (ha, wait_for),
    ):
        bridge = MQTTBridge(
            booth,
            device_id,
            host="127.0.0.1",
            port=port,
            username="booth",
            password="synthetic-fixture",
            ca_file=cert,
            plain=False,
            share_playback_details=False,
            read_only=True,
        )
        subscribe = bridge.client.subscribe
        subscriptions = []

        def record_subscriptions(topics):
            subscriptions.extend(topic for topic, _options in topics)
            return subscribe(topics)

        monkeypatch.setattr(bridge.client, "subscribe", record_subscriptions)
        with bridge:
            wait_for("availability", lambda payload: payload == b"online")
            status = json.loads(wait_for("status")[0])
            assert subscriptions == [f"{prefix}/request/status"]
            assert not bridge.command_worker.is_alive()
            assert status["room"] == {
                "available": False,
                "state": "online",
                "join_url": None,
                "slug": None,
            }
            assert status["playback"] == {
                "status": "playing",
                "title": None,
                "artist": None,
                "singer": None,
            }

            work = command(action="stop")
            publish(ha, prefix, "room/command", work)
            bridge._on_message(
                bridge.client,
                None,
                SimpleNamespace(
                    retain=False,
                    topic=f"{prefix}/room/command",
                    payload=json.dumps(work).encode(),
                ),
            )
            publish(ha, prefix, "request/status", {})
            confirmed = json.loads(
                wait_for(
                    "status",
                    lambda data: (
                        json.loads(data)["published_at"] > status["published_at"]
                    ),
                )[0]
            )
            assert confirmed["room"] == status["room"]
            assert bridge.pending.empty()
            assert booth.actions == []


@pytest.fixture
def mqtt_bridge(tmp_path):
    """Run an isolated TLS broker with the actual desktop MQTT adapter."""
    device_id = str(uuid4())
    prefix = f"karabooth/v1/{device_id}"
    booth = LiveBooth(device_id, "KaraBooth on Studio PC")
    ha_config = tmp_path / "ha"
    ha_config.mkdir()
    (ha_config / "configuration.yaml").write_text("{}")
    with (
        broker(tmp_path, prefix) as (port, cert),
        MQTTBridge(
            booth,
            device_id,
            host="127.0.0.1",
            port=port,
            username="booth",
            password="synthetic-fixture",
            ca_file=cert,
            plain=False,
            share_playback_details=False,
        ),
    ):
        yield device_id, booth, port, cert, ha_config


@pytest.mark.enable_socket
@pytest.mark.parametrize("discover", [False, True], ids=["manual", "discovery"])
async def test_home_assistant_pairs_and_controls_a_real_broker(
    hass,
    enable_custom_integrations,
    mqtt_bridge,
    monkeypatch,
    discover,
):
    from homeassistant.components import mqtt as ha_mqtt
    from homeassistant.config_entries import SOURCE_MQTT, SOURCE_USER
    from homeassistant.data_entry_flow import FlowResultType
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry

    device_id, booth, port, cert, ha_config = mqtt_bridge
    hass.config.config_dir = str(ha_config)
    monkeypatch.setattr(
        "homeassistant.components.mqtt.client.certifi.where", lambda: str(cert)
    )
    mqtt_entry = MockConfigEntry(
        domain="mqtt",
        version=2,
        minor_version=1,
        data={
            "broker": "127.0.0.1",
            "port": port,
            "protocol": "5",
            "certificate": "auto",
            "username": "ha",
            "password": "synthetic-fixture",
        },
        options={"discovery": discover},
    )
    mqtt_entry.add_to_hass(hass)
    installed = None
    try:
        assert await hass.config_entries.async_setup(mqtt_entry.entry_id)
        async with asyncio.timeout(5):
            while not ha_mqtt.is_connected(hass):
                await asyncio.sleep(0.02)

        flow = hass.config_entries.flow
        if discover:
            async with asyncio.timeout(10):
                while not (
                    pending := flow.async_progress_by_handler(
                        "karabooth", match_context={"source": SOURCE_MQTT}
                    )
                ):
                    await asyncio.sleep(0.02)
            assert len(pending) == 1
            assert pending[0]["step_id"] == "mqtt_discovery_confirm"
            assert pending[0]["context"]["unique_id"] == device_id
            assert pending[0]["context"]["title_placeholders"] == {"name": booth.name}
            setup = await flow.async_configure(pending[0]["flow_id"], {})
        else:
            setup = await flow.async_init("karabooth", context={"source": SOURCE_USER})
            assert setup["type"] is FlowResultType.MENU
            setup = await flow.async_configure(
                setup["flow_id"], {"next_step_id": "mqtt"}
            )
            assert setup["type"] is FlowResultType.FORM
            setup = await flow.async_configure(
                setup["flow_id"], {"device_id": device_id}
            )
        assert setup["type"] is FlowResultType.CREATE_ENTRY
        installed = setup["result"]
        assert installed.title == booth.name
        await hass.async_block_till_done()
        device = dr.async_get(hass).async_get_device_by_identifier(
            ("karabooth", device_id), installed.entry_id
        )
        assert device is not None and device.name == booth.name
        registry = er.async_get(hass)
        player_id = registry.async_get_entity_id("media_player", "karabooth", f"{device_id}_playback")
        room_id = registry.async_get_entity_id("sensor", "karabooth", f"{device_id}_room_state")
        switch_id = registry.async_get_entity_id("switch", "karabooth", f"{device_id}_live_queue")
        assert player_id and room_id and switch_id
        async with asyncio.timeout(5):
            while (player := hass.states.get(player_id)) is None or player.state != "playing":
                await asyncio.sleep(0.02)
        assert hass.states.get(room_id).state == "stopped"

        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": switch_id},
            blocking=True,
        )
        assert booth.actions == [{"action": "start"}]
        await hass.services.async_call(
            "switch",
            "turn_off",
            {"entity_id": switch_id},
            blocking=True,
        )
        assert booth.actions == [{"action": "start"}, {"action": "stop"}]
    finally:
        if installed is not None:
            await hass.config_entries.async_unload(installed.entry_id)
        await hass.config_entries.async_unload(mqtt_entry.entry_id)
        await hass.async_block_till_done()
