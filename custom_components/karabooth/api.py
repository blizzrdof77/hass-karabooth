"""Narrow, authenticated client for the KaraBooth companion bridge."""

import json
import re
from dataclasses import dataclass
from typing import Literal, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
from yarl import URL

type PlaybackState = Literal["playing", "paused", "idle"]
type RoomState = Literal[
    "stopped", "starting", "online", "reconnecting", "stopping", "failed"
]
type RoomAction = Literal["start", "stop"]

_TIMEOUT = ClientTimeout(total=13, connect=4)
_JSON_LIMIT = 64 * 1024
_JPEG_LIMIT = 2 * 1024 * 1024
_ROOM_CODE = re.compile(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]")
_RESERVED_ROOM_CODES = frozenset(
    {
        "api",
        "v1",
        "assets",
        "singer",
        "healthz",
        "admin",
        "host",
        "login",
        "logout",
        "account",
        "settings",
        "status",
        "help",
        "support",
        "robots",
        "favicon",
        "app",
        "mobile",
    }
)
_ROOM_STATES = frozenset(
    {"stopped", "starting", "online", "reconnecting", "stopping", "failed"}
)
_PLAYBACK_STATES = frozenset({"playing", "paused", "idle"})


class KaraBoothError(Exception):
    """The bridge operation did not complete."""


class KaraBoothAuthError(KaraBoothError):
    """The bridge rejected its dedicated token."""


class KaraBoothConnectionError(KaraBoothError):
    """The bridge could not be reached."""


class KaraBoothProtocolError(KaraBoothError):
    """The bridge returned unexpected or unsupported data."""


class KaraBoothActionError(KaraBoothError):
    """The bridge could not apply the Live Queue action."""


@dataclass(frozen=True, slots=True)
class KaraBoothRoom:
    """Live Queue state from the bridge."""

    available: bool
    state: RoomState
    join_url: str | None
    slug: str | None


@dataclass(frozen=True, slots=True)
class KaraBoothQueue:
    """Counts from the published queue view."""

    queued: int
    pending: int
    truncated: bool


@dataclass(frozen=True, slots=True)
class KaraBoothPlayback:
    """Read-only view of the current performance."""

    status: PlaybackState
    title: str | None
    artist: str | None
    singer: str | None


@dataclass(frozen=True, slots=True)
class KaraBoothStatus:
    """A snapshot shared by all KaraBooth entities."""

    device_id: str
    kara_booth_version: str | None
    host_online: bool
    room: KaraBoothRoom | None
    queue: KaraBoothQueue | None
    playback: KaraBoothPlayback | None
    screen_configured: bool
    device_name: str | None = None
    control_key_required: bool = False


class KaraBoothTransport(Protocol):
    """A data source and explicit Live Queue control for the coordinator."""

    async def async_get_status(self) -> KaraBoothStatus:
        """Return the current bridge snapshot."""

    async def async_set_room(self, action: RoomAction, slug: str | None = None) -> None:
        """Request Live Queue start or stop."""

    async def async_get_screen(self) -> bytes | None:
        """Return a Singer Screen image when set up."""


def normalize_endpoint(value: str) -> str:
    """Accept a verified-HTTPS origin or literal HTTP loopback with a port."""
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 2048
        or any(
            character.isspace() or ord(character) < 33 or ord(character) == 127
            for character in value
        )
        or any(character in value for character in "\\?#")
    ):
        raise ValueError("Expected a bridge origin")
    parsed = urlsplit(value)
    if (
        not parsed.hostname
        or "%" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.port == 0
        or parsed.netloc.endswith(":")
    ):
        raise ValueError("Expected a bridge origin")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http"
        and parsed.port is not None
        and parsed.netloc == f"127.0.0.1:{parsed.port}"
    ):
        raise ValueError("HTTPS or explicit HTTP loopback required")
    # aiohttp uses yarl. Normalize with the same parser before saving/connecting.
    return str(URL(value).origin())


def valid_token(value: str) -> bool:
    """Accept a URL-safe, dedicated bridge bearer token."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{32,256}", value) is not None
    )


def valid_control_key(value: object) -> bool:
    """Accept the desktop-generated MQTT control key."""
    return (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None
    )


def _parse_device_name(value: object) -> str | None:
    """Ignore malformed optional labels without discarding an otherwise valid status."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    try:
        if len(value.encode("utf-8")) <= 128:
            return value.strip() or None
    except UnicodeEncodeError:
        pass
    return None


def valid_room_code(value: str) -> bool:
    """Apply the released KaraBooth public room code rules."""
    return _ROOM_CODE.fullmatch(value) is not None and value not in _RESERVED_ROOM_CODES


def valid_bridge_id(value: object) -> bool:
    """Require the canonical UUID v4 that also scopes the broker topics."""
    if not isinstance(value, str):
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return uid.version == 4 and str(uid) == value


def _object(value: object, *fields: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(field not in value for field in fields):
        raise KaraBoothProtocolError("Expected a JSON object from the bridge")
    return value


def _boolean(value: object) -> bool:
    if not isinstance(value, bool):
        raise KaraBoothProtocolError("Expected a boolean from the bridge")
    return value


def _optional_text(value: object, maximum: int = 1024) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum:
        raise KaraBoothProtocolError("Invalid text value from the bridge")
    return value


def _count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 100:
        raise KaraBoothProtocolError("Invalid queue count from the bridge")
    return value


def _parse_room(value: object) -> KaraBoothRoom:
    room = _object(value, "available", "state", "join_url", "slug")
    state = room.get("state")
    if not isinstance(state, str) or state not in _ROOM_STATES:
        raise KaraBoothProtocolError("Unknown Live Queue state from the bridge")
    slug = _optional_text(room.get("slug"), 48)
    join_url = _optional_text(room.get("join_url"), 128)
    if (slug is not None and not valid_room_code(slug)) or (
        join_url is not None
        and (slug is None or join_url != f"https://queue.thepropervolume.com/{slug}")
    ):
        raise KaraBoothProtocolError("Invalid public Live Queue URL from the bridge")
    return KaraBoothRoom(
        _boolean(room.get("available")), cast("RoomState", state), join_url, slug
    )


def parse_status(value: object) -> KaraBoothStatus:
    """Validate a revision-1 bridge status and project typed public entities."""
    status = _object(
        value,
        "api_version",
        "device_id",
        "kara_booth_version",
        "host_online",
        "room",
        "queue",
        "playback",
        "screen_configured",
    )
    if type(status.get("api_version")) is not int or status["api_version"] != 1:
        raise KaraBoothProtocolError("Unsupported bridge API version")
    device_id = status.get("device_id")
    if not isinstance(device_id, str) or not valid_bridge_id(device_id):
        raise KaraBoothProtocolError("Invalid bridge device ID")

    host_online = _boolean(status.get("host_online"))
    room = status.get("room")
    queue = status.get("queue")
    playback = status.get("playback")
    if not host_online and any(item is not None for item in (room, queue, playback)):
        raise KaraBoothProtocolError("An offline bridge returned stale show data")
    queue_state = None
    if queue is not None:
        queue = _object(queue, "queued", "pending", "truncated")
        queued = _count(queue.get("queued"))
        pending = _count(queue.get("pending"))
        if queued + pending > 100:
            raise KaraBoothProtocolError("Invalid queue counts from the bridge")
        queue_state = KaraBoothQueue(queued, pending, _boolean(queue.get("truncated")))
    playback_state = None
    if playback is not None:
        playback = _object(playback, "status", "title", "artist", "singer")
        play_state = playback.get("status")
        if not isinstance(play_state, str) or play_state not in _PLAYBACK_STATES:
            raise KaraBoothProtocolError("Unknown playback state from the bridge")
        playback_state = KaraBoothPlayback(
            cast("PlaybackState", play_state),
            _optional_text(playback.get("title")),
            _optional_text(playback.get("artist")),
            _optional_text(playback.get("singer")),
        )
    return KaraBoothStatus(
        device_id,
        _optional_text(status.get("kara_booth_version"), 80),
        host_online,
        _parse_room(room) if room is not None else None,
        queue_state,
        playback_state,
        _boolean(status.get("screen_configured")),
        _parse_device_name(status.get("deviceName")),
        _boolean(status.get("control_key_required", False)),
    )


async def _read_body(response: ClientResponse, maximum: int) -> bytes:
    length = response.content_length
    if length is not None and length > maximum:
        raise KaraBoothProtocolError("Bridge response exceeds its size limit")
    result = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        if len(result) + len(chunk) > maximum:
            raise KaraBoothProtocolError("Bridge response exceeds its size limit")
        result.extend(chunk)
    return bytes(result)


class KaraBoothClient:
    """Call explicit bridge routes using Home Assistant's shared HTTP session."""

    def __init__(self, session: ClientSession, endpoint: str, token: str) -> None:
        """Store a validated origin and its separate bridge credential."""
        self._session = session
        self._origin = URL(normalize_endpoint(endpoint))
        if not valid_token(token):
            raise ValueError("Invalid bridge token format")
        self._authorization = f"Bearer {token}"

    async def _request(
        self,
        path: str,
        content_type: str,
        maximum: int,
        payload: dict[str, str] | None = None,
    ) -> bytes | None:
        try:
            async with self._session.request(
                "GET" if payload is None else "POST",
                self._origin.with_path(path),
                allow_redirects=False,
                auto_decompress=False,
                headers={
                    "Accept": content_type,
                    "Accept-Encoding": "identity",
                    "Authorization": self._authorization,
                },
                json=payload,
                timeout=_TIMEOUT,
                ssl=True,
            ) as response:
                if response.status in (401, 403):
                    raise KaraBoothAuthError("The bridge rejected the token")
                if path == "/v1/screen" and response.status in (404, 503):
                    return None
                if payload is not None and response.status in (400, 409, 422, 503):
                    raise KaraBoothActionError(
                        "The bridge could not apply the Live Queue action"
                    )
                if response.status != 200 and not (
                    payload is not None and response.status == 202
                ):
                    raise KaraBoothConnectionError(
                        "The bridge did not return a successful response"
                    )
                if (
                    response.content_type != content_type
                    or response.headers.get("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise KaraBoothProtocolError(
                        "The bridge returned an unexpected content type"
                    )
                return await _read_body(response, maximum)
        except ClientError, TimeoutError:
            # Transport exceptions can include request URLs, headers or a response
            # body. Report a fixed message to Home Assistant instead.
            raise KaraBoothConnectionError(
                "Could not reach the KaraBooth bridge"
            ) from None

    async def _request_json(
        self, path: str, payload: dict[str, str] | None = None
    ) -> dict[str, object]:
        body = await self._request(path, "application/json", _JSON_LIMIT, payload)
        if body is None:
            raise KaraBoothProtocolError("The bridge returned an empty response")
        try:
            return _object(json.loads(body.decode("utf-8")))
        except ValueError, RecursionError:
            raise KaraBoothProtocolError("The bridge returned invalid JSON") from None

    async def async_get_status(self) -> KaraBoothStatus:
        """Read the bridge identity and current status."""
        return parse_status(await self._request_json("/v1/status"))

    async def async_set_room(self, action: RoomAction, slug: str | None = None) -> None:
        """Request Live Queue start or stop without replaying on failure."""
        if action not in ("start", "stop") or (
            slug is not None and (action != "start" or not valid_room_code(slug))
        ):
            raise KaraBoothActionError("Invalid Live Queue action or room code")
        payload: dict[str, str] = {"action": action}
        if slug is not None:
            payload["slug"] = slug
        reply = await self._request_json("/v1/room", payload)
        if reply.get("accepted") is not True:
            raise KaraBoothProtocolError(
                "The bridge did not accept the Live Queue action"
            )

    async def async_get_screen(self) -> bytes | None:
        """Read the optional singer-screen JPEG."""
        image = await self._request("/v1/screen", "image/jpeg", _JPEG_LIMIT)
        if image is not None and not (
            image.startswith(b"\xff\xd8\xff") and image.endswith(b"\xff\xd9")
        ):
            raise KaraBoothProtocolError("The bridge returned an invalid JPEG")
        return image
