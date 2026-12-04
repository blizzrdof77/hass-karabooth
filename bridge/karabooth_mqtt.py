"""Publish one KaraBooth bridge to the paired Home Assistant MQTT broker."""

from __future__ import annotations

import json
import logging
import math
import ssl
import threading
import time
from collections import OrderedDict
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING, Self
from uuid import UUID

from paho.mqtt import client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.subscribeoptions import SubscribeOptions

if __package__:
    from .karabooth_errors import HostError
else:
    from karabooth_errors import HostError

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Protocol

    class BoothBridge(Protocol):
        def status(self) -> dict: ...
        def apply_room_request(self, body: object) -> None: ...


STATUS_INTERVAL = 12
STATUS_EXPIRY = 45
COMMAND_EXPIRY = 15
COMMAND_ERRORS = {
    "busy",
    "invalid-request",
    "not-running",
    "room-unavailable",
    "unavailable",
}
_LOGGER = logging.getLogger(__name__)


def _request_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if str(UUID(value, version=4)) == value else None
    except ValueError:
        return None


def _fresh(t: object) -> bool:
    return (
        type(t) in (int, float)
        and math.isfinite(t)
        and -10 <= time.time() - t <= COMMAND_EXPIRY
    )


class MQTTBridge:
    """Scope retained state and desired actions to a single device topic root."""

    def __init__(
        self,
        bridge: BoothBridge,
        device_id: str,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        ca_file: Path | None,
        plain: bool,
        share_playback_details: bool,
        read_only: bool = False,
    ) -> None:
        self.bridge = bridge
        self.prefix = f"karabooth/v1/{device_id}"
        self.share_playback_details = share_playback_details
        self.read_only = read_only
        self.closed = threading.Event()
        self.connected = threading.Event()
        self.refresh = threading.Event()
        self.generation = 0
        self.pending: Queue[tuple[int, str, object, dict]] = Queue(maxsize=1)
        self.receipts: OrderedDict[str, tuple[dict, dict]] = OrderedDict()
        self.status_worker = threading.Thread(target=self._status_loop, daemon=True)
        self.command_worker = threading.Thread(target=self._command_loop, daemon=True)

        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"karabooth-{device_id}",
            protocol=mqtt.MQTTv5,
        )
        self.client.username_pw_set(username, password)
        if not plain:
            context = ssl.create_default_context(
                cafile=str(ca_file) if ca_file else None
            )
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            self.client.tls_set_context(context)
        self.client.max_inflight_messages_set(8)
        self.client.max_queued_messages_set(16)
        self.client.reconnect_delay_set(min_delay=1, max_delay=20)
        self.client.will_set(self._topic("availability"), "offline", qos=1, retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.connect_async(host, port=port, keepalive=20, clean_start=True)

    def __enter__(self) -> Self:
        self.client.loop_start()
        self.status_worker.start()
        if not self.read_only:
            self.command_worker.start()
        return self

    def __exit__(self, *_args) -> None:
        self.closed.set()
        self.refresh.set()
        # A read in flight can outlast shutdown. Workers check closed again before
        # publishing, and new room commands are fenced by the same flag.
        if self.connected.is_set():
            for suffix, payload in (("availability", "offline"), ("status", "")):
                result = self.client.publish(
                    self._topic(suffix), payload, qos=1, retain=True
                )
                try:
                    result.wait_for_publish(timeout=2)
                except RuntimeError, ValueError:
                    pass
        self.client.disconnect()
        self.client.loop_stop()
        self.status_worker.join(timeout=1)
        # Give a mutation already handed to the desktop a chance to settle.
        if not self.read_only:
            self.command_worker.join(timeout=10)

    def _topic(self, suffix: str) -> str:
        return f"{self.prefix}/{suffix}"

    def _on_connect(self, client, _userdata, _flags, reason, _properties) -> None:
        if reason.is_failure:
            _LOGGER.warning("The MQTT broker rejected the KaraBooth bridge connection.")
            return
        if self.closed.is_set():
            return
        # Forward the publish's original retain flag and omit retained messages
        # on subscribe, including writes left behind by a prior command client.
        options = SubscribeOptions(qos=1, retainAsPublished=True, retainHandling=2)
        subscriptions = [(self._topic("request/status"), options)]
        if not self.read_only:
            subscriptions.append((self._topic("room/command"), options))
        client.subscribe(subscriptions)
        self.generation += 1
        client.publish(self._topic("availability"), "online", qos=1, retain=True)
        self.connected.set()
        self.refresh.set()

    def _on_disconnect(self, _client, _userdata, _flags, _reason, _properties) -> None:
        self.connected.clear()

    def _on_message(self, _client, _userdata, message) -> None:
        if self.closed.is_set() or not self.connected.is_set() or message.retain:
            return
        if message.topic == self._topic("request/status"):
            if message.payload == b"{}":
                self.refresh.set()
            return
        if (
            self.read_only
            or message.topic != self._topic("room/command")
            or len(message.payload) > 256
        ):
            return
        try:
            payload = json.loads(message.payload)
        except ValueError, RecursionError:
            return
        if type(payload) is not dict or not (
            request_id := _request_id(payload.get("request_id"))
        ):
            return
        sent_at = payload.get("sent_at")
        body = {
            key: value
            for key, value in payload.items()
            if key not in ("request_id", "sent_at")
        }
        generation = self.generation
        if not _fresh(sent_at):
            self._reply(generation, request_id, "invalid-request")
            return
        try:
            self.pending.put_nowait((generation, request_id, sent_at, body))
        except Full:
            self._reply(generation, request_id, "busy")

    def _is_current(self, generation: int) -> bool:
        return (
            self.connected.is_set()
            and not self.closed.is_set()
            and generation == self.generation
        )

    def _status_loop(self) -> None:
        while not self.closed.is_set():
            self.refresh.wait(STATUS_INTERVAL)
            self.refresh.clear()
            generation = self.generation
            if not self._is_current(generation):
                continue
            try:
                status = self.bridge.status()
            except HostError as error:
                # A failed CLI projection isn't proof that Booth exited. Expire
                # the prior update instead of broadcasting a fictitious state.
                _LOGGER.debug("KaraBooth status unavailable for MQTT: %s", error.code)
                continue
            if not self._is_current(generation):
                continue
            if self.read_only and isinstance(room := status.get("room"), dict):
                status = {
                    **status,
                    "room": {
                        **room,
                        "available": False,
                        "join_url": None,
                        "slug": None,
                    },
                }
            playback = status.get("playback")
            if isinstance(playback, dict) and not self.share_playback_details:
                status = {
                    **status,
                    "playback": {
                        **playback,
                        "title": None,
                        "artist": None,
                        "singer": None,
                    },
                }
            props = Properties(PacketTypes.PUBLISH)
            props.MessageExpiryInterval = STATUS_EXPIRY
            status = {**status, "published_at": time.time()}
            self.client.publish(
                self._topic("status"),
                json.dumps(status),
                qos=1,
                retain=True,
                properties=props,
            )

    def _command_loop(self) -> None:
        while not self.closed.is_set():
            try:
                generation, request_id, sent_at, body = self.pending.get(timeout=0.25)
            except Empty:
                continue
            if not self._is_current(generation):
                continue
            if not _fresh(sent_at):
                self._reply(generation, request_id, "invalid-request")
                continue
            if receipt := self.receipts.get(request_id):
                prior, response = receipt
                self._reply(
                    generation,
                    request_id,
                    response.get("error") if prior == body else "invalid-request",
                )
                continue
            error = None
            try:
                self.bridge.apply_room_request(body)
            except HostError as exc:
                error = exc.code if exc.code in COMMAND_ERRORS else "unavailable"
            response = (
                {"accepted": True}
                if error is None
                else {"accepted": False, "error": error}
            )
            self.receipts[request_id] = (body, response)
            if len(self.receipts) > 128:
                self.receipts.popitem(last=False)
            self._reply(generation, request_id, error)
            self.refresh.set()

    def _reply(self, generation: int, request_id: str, error: str | None) -> None:
        if self._is_current(generation):
            reply = {"request_id": request_id, "accepted": error is None}
            if error is not None:
                reply["error"] = error
            props = Properties(PacketTypes.PUBLISH)
            props.MessageExpiryInterval = COMMAND_EXPIRY
            self.client.publish(
                self._topic("room/reply"),
                json.dumps(reply),
                qos=1,
                retain=False,
                properties=props,
            )
