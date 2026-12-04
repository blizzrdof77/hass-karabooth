"""Use the Home Assistant MQTT connection for one explicitly paired bridge."""

import asyncio
import hmac
import json
import math
from collections.abc import Callable
from dataclasses import replace
from time import time
from uuid import uuid4

from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .api import (
    KaraBoothActionError,
    KaraBoothClient,
    KaraBoothConnectionError,
    KaraBoothProtocolError,
    KaraBoothStatus,
    RoomAction,
    parse_status,
    valid_bridge_id,
    valid_control_key,
    valid_room_code,
)

_SNAPSHOT_LIMIT = 64 * 1024
_REPLY_LIMIT = 1024
_STATUS_TTL = 45.0
_FUTURE_SKEW = 10.0
_PAIR_TIMEOUT = 15.0
_COMMAND_TIMEOUT = 12.0
_REQUEST_TIMEOUT = 4.0


class KaraBoothMqttNotConfigured(KaraBoothConnectionError):
    """The Home Assistant MQTT integration is unavailable."""


def _parse_object(payload: object, maximum: int) -> dict[str, object] | None:
    if not isinstance(payload, bytes) or len(payload) > maximum:
        return None
    try:
        value = json.loads(payload.decode("utf-8"))
    except ValueError, RecursionError:
        return None
    return value if isinstance(value, dict) else None


def _signature(key: str, *fields: str | int | None) -> str:
    """Sign the compact JSON array shared with the desktop publisher."""
    encoded = json.dumps(fields, separators=(",", ":")).encode("ascii")
    return hmac.digest(key.encode("utf-8"), encoded, "sha256").hex()


class KaraBoothMqttClient:
    """Subscribe to fresh state and send bounded, correlated room requests."""

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        camera: KaraBoothClient | None = None,
        *,
        control_key: str | None = None,
    ) -> None:
        """Scope all topics to a user-provided bridge identity."""
        if not valid_bridge_id(device_id):
            raise ValueError("Invalid bridge device ID")
        self._hass = hass
        self._device_id = device_id
        self._topic_base = f"karabooth/v1/{device_id}/"
        self._camera = camera
        self._control_key = control_key if valid_control_key(control_key) else None
        self._offline = KaraBoothStatus(device_id, None, False, None, None, None, False)
        self._listener: Callable[[KaraBoothStatus], None] | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._connected = False
        self._bridge_online = False
        self._started = False
        self._ready = asyncio.Event()
        self._deadline: asyncio.TimerHandle | None = None
        self._latest: KaraBoothStatus | None = None
        self._last_status: KaraBoothStatus | None = None
        self._published_at: float | None = None
        self._last_request = -math.inf
        self._pending: tuple[str, asyncio.Future[bool], str | None] | None = None

    async def async_start(self) -> None:
        """Attach only to Home Assistant's configured MQTT client."""
        if self._started:
            return
        if not await mqtt.async_wait_for_mqtt_client(self._hass):
            raise KaraBoothMqttNotConfigured("Configure Home Assistant MQTT")
        try:
            self._connected = mqtt.is_connected(self._hass)
            self._started = True
            self._unsubs.append(
                mqtt.async_subscribe_connection_status(
                    self._hass, self._async_connection_changed
                )
            )
            for suffix, handler in (
                ("availability", self._async_availability),
                ("status", self._async_status),
                ("room/reply", self._async_reply),
            ):
                self._unsubs.append(
                    await mqtt.async_subscribe(
                        self._hass,
                        self._topic_base + suffix,
                        handler,
                        qos=1,
                        encoding=None,
                    )
                )
        except HomeAssistantError, KeyError:
            self.async_close()
            raise KaraBoothMqttNotConfigured("Configure Home Assistant MQTT") from None
        except asyncio.CancelledError:
            self.async_close()
            raise

    @callback
    def async_set_listener(self, listener: Callable[[KaraBoothStatus], None]) -> None:
        """Deliver push updates to the config entry's shared coordinator."""
        self._listener = listener
        self._notify()

    @callback
    def async_close(self) -> None:
        """Remove subscriptions and prevent any late replies from taking effect."""
        self._started = False
        self._connected = False
        self._bridge_online = False
        self._listener = None
        self._clear_snapshot()
        self._reject_pending()
        self._ready.set()
        for unsub in reversed(self._unsubs):
            unsub()
        self._unsubs.clear()

    @callback
    def _async_connection_changed(self, connected: bool) -> None:
        if not self._started or self._connected == connected:
            return
        self._connected = connected
        if not connected:
            self._bridge_online = False
            self._clear_snapshot()
            self._reject_pending()
            self._notify()

    @callback
    def _async_availability(self, message: mqtt.ReceiveMessage) -> None:
        if not self._started or not self._connected:
            return
        if message.payload == b"online":
            self._bridge_online = True
        elif message.payload in (b"offline", b""):
            self._bridge_online = False
            self._clear_snapshot()
            self._reject_pending()
        else:
            return
        self._notify()

    @callback
    def _async_status(self, message: mqtt.ReceiveMessage) -> None:
        if not self._started or not self._connected:
            return
        if message.payload == b"":
            self._clear_snapshot()
            self._notify()
            return
        value = _parse_object(message.payload, _SNAPSHOT_LIMIT)
        if value is None:
            return
        published_at = value.get("published_at")
        if type(published_at) not in (int, float):
            return
        now = time()
        if not now - _STATUS_TTL < published_at <= now + _FUTURE_SKEW:
            return
        if self._published_at is not None and published_at <= self._published_at:
            return
        try:
            snapshot = parse_status(value)
        except KaraBoothProtocolError:
            return
        if snapshot.device_id != self._device_id:
            return
        if snapshot.screen_configured and self._camera is None:
            snapshot = replace(snapshot, screen_configured=False)
        if (
            snapshot.control_key_required
            and self._control_key is None
            and snapshot.room is not None
        ):
            snapshot = replace(snapshot, room=replace(snapshot.room, available=False))
        self._latest = snapshot
        self._published_at = published_at
        if self._deadline is not None:
            self._deadline.cancel()
        self._deadline = self._hass.loop.call_later(
            _STATUS_TTL - max(0.0, now - published_at), self._expire
        )
        self._notify()

    @callback
    def _async_reply(self, message: mqtt.ReceiveMessage) -> None:
        if message.retain or self._pending is None:
            return
        request_id, future, signing_key = self._pending
        value = _parse_object(message.payload, _REPLY_LIMIT)
        if (
            not self._bridge_online
            or future.done()
            or value is None
            or value.get("request_id") != request_id
            or not isinstance(accepted := value.get("accepted"), bool)
        ):
            return
        if signing_key is not None:
            error = value.get("error")
            signature = value.get("signature")
            if (
                (error is not None and not isinstance(error, str))
                or accepted != (error is None)
                or not isinstance(signature, str)
                or len(signature) != 64
                or not signature.isascii()
                or not hmac.compare_digest(
                    signature,
                    _signature(signing_key, self._device_id, request_id, error),
                )
            ):
                return
        future.set_result(accepted)

    @callback
    def _clear_snapshot(self) -> None:
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None
        self._latest = None
        self._published_at = None

    @callback
    def _expire(self) -> None:
        self._deadline = None
        self._clear_snapshot()
        self._reject_pending()
        self._notify()

    @callback
    def _reject_pending(self) -> None:
        if self._pending is not None and not self._pending[1].done():
            self._pending[1].set_result(False)

    def _current(self) -> KaraBoothStatus:
        return (self._latest or self._offline) if self._bridge_online else self._offline

    @callback
    def _notify(self) -> None:
        if self._bridge_online and self._latest is not None:
            self._ready.set()
        else:
            self._ready.clear()
        status = self._current()
        if self._listener is not None and status != self._last_status:
            self._last_status = status
            self._listener(status)

    async def async_pair(self) -> KaraBoothStatus:
        """Pair only while this bridge has a fresh online heartbeat."""
        await self.async_start()
        try:
            async with asyncio.timeout(_PAIR_TIMEOUT):
                await self._ready.wait()
                if not self._bridge_online or self._latest is None:
                    raise KaraBoothConnectionError("MQTT bridge offline")
                return self._latest
        except TimeoutError:
            raise KaraBoothConnectionError("MQTT bridge offline") from None

    async def async_get_status(self) -> KaraBoothStatus:
        """Read the last valid push snapshot or the offline projection."""
        return self._current()

    async def async_request_status(self) -> None:
        """Ask an already online companion to refresh when possible."""
        now = self._hass.loop.time()
        if (
            not self._connected
            or not self._bridge_online
            or now - self._last_request < 1
        ):
            return
        self._last_request = now
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT):
                await mqtt.async_publish(
                    self._hass,
                    self._topic_base + "request/status",
                    "{}",
                    qos=1,
                    retain=False,
                )
        except HomeAssistantError, TimeoutError, KeyError:
            # A missed optional refresh never replaces the last pushed status.
            return

    async def async_set_room(self, action: RoomAction, slug: str | None = None) -> None:
        """Send one explicit action and wait for its short-lived acknowledgement."""
        status = self._current()
        signing_key = self._control_key if status.control_key_required else None
        if (
            not self._connected
            or not status.host_online
            or status.room is None
            or not status.room.available
            or self._pending is not None
            or action not in ("start", "stop")
            or (slug is not None and (action != "start" or not valid_room_code(slug)))
        ):
            raise KaraBoothActionError("The MQTT Live Queue control is unavailable")
        request_id = str(uuid4())
        future: asyncio.Future[bool] = self._hass.loop.create_future()
        self._pending = (request_id, future, signing_key)
        try:
            sent_at = time()
            payload = {"request_id": request_id, "sent_at": sent_at, "action": action}
            if slug is not None:
                payload["slug"] = slug
            if signing_key is not None:
                signed_at = int(sent_at)
                payload["sent_at"] = signed_at
                payload["signature"] = _signature(
                    signing_key, self._device_id, request_id, signed_at, action, slug
                )
            async with asyncio.timeout(_COMMAND_TIMEOUT):
                await mqtt.async_publish(
                    self._hass,
                    self._topic_base + "room/command",
                    json.dumps(payload, separators=(",", ":")),
                    qos=1,
                    retain=False,
                )
                if not await future:
                    raise KaraBoothActionError(
                        "The bridge rejected the Live Queue action"
                    )
        except HomeAssistantError, TimeoutError, KeyError:
            raise KaraBoothActionError(
                "The MQTT Live Queue action did not confirm"
            ) from None
        finally:
            self._pending = None
            if not future.done():
                future.cancel()

    async def async_get_screen(self) -> bytes | None:
        """Keep private screen snapshots on an explicitly configured HTTPS channel."""
        if self._camera is not None and self._current().screen_configured:
            return await self._camera.async_get_screen()
        return None
