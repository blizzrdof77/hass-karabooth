#!/usr/bin/env python3
"""Expose a small KaraBooth control surface to a paired Home Assistant instance."""

import argparse
import base64
import csv
import getpass
import json
import os
import re
import secrets
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from hmac import compare_digest
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

if __package__:
    from .karabooth_discovery import advertise, listener_endpoint
    from .karabooth_errors import HostError
else:
    from karabooth_discovery import advertise, listener_endpoint
    from karabooth_errors import HostError

VERSION = 1
PORT = 48320
BOOTH_PROFILE_NAME = "proper-karaoke-booth"
BOOTH_PAIRING_FILE = "home-assistant.json"
MAX_FRAME_BYTES = 2 * 1024 * 1024
CLI_TIMEOUT = 7.0
ROOM_STATES = {"stopped", "starting", "online", "reconnecting", "stopping", "failed"}
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,46}[a-z0-9]\Z")
RESERVED = {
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
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
LAN_NETWORKS = tuple(
    IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


@dataclass(frozen=True)
class Pairing:
    device_id: str
    token: str


def _windows_command(name: str, *args: str) -> bytes:
    program = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name
    return subprocess.check_output(
        [str(program), *args],
        timeout=6,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _windows_sid() -> str:
    data = _windows_command("whoami.exe", "/user", "/fo", "csv", "/nh").decode(
        "ascii", errors="replace"
    )
    sid = next(csv.reader([data.strip()]))[1]
    if not re.fullmatch(r"S-1-(?:\d+-)*\d+", sid):
        raise ValueError("Cannot determine the current Windows user.")
    return sid


def _windows_private(path: Path, sid: str) -> None:
    allowed = f"'{sid}', 'S-1-5-18'"
    literal_path = "'" + str(path).replace("'", "''") + "'"
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$acl = [System.IO.File]::GetAccessControl({literal_path})\n"
        f"if (!$acl.AreAccessRulesProtected -or $acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value -ne '{sid}') {{ exit 1 }}\n"
        "$all = $acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier])\n"
        f"if ($all | Where-Object {{ $_.AccessControlType -eq 'Allow' -and $_.IdentityReference.Value -notin @({allowed}) }}) {{ exit 1 }}\n"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    _windows_command(
        "WindowsPowerShell/v1.0/powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded,
    )


def _file_info(path: Path) -> os.stat_result:
    info = path.lstat()
    is_reparse = getattr(info, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    )
    if not stat.S_ISREG(info.st_mode) or is_reparse:
        raise ValueError("Use an owner-controlled regular bridge configuration file.")
    if os.name != "nt" and (
        info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError(
            "The bridge configuration must be owned by you with mode 0600."
        )
    return info


def init_pairing(path: Path) -> Pairing:
    """Create a separate bridge credential and never overwrite a prior pairing."""
    pairing = Pairing(str(uuid4()), secrets.token_urlsafe(32))
    _write_private(path, json.dumps(vars(pairing)).encode("ascii") + b"\n")
    return pairing


def _write_private(path: Path, content: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _new_config(path) as out:
        created = os.fstat(out.fileno())
        try:
            if os.name == "nt":
                sid = _windows_sid()
                _windows_command(
                    "icacls.exe",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"*{sid}:(F)",
                    "*S-1-5-18:(F)",
                )
                _windows_private(path, sid)
            out.write(content)
        except ValueError, OSError, subprocess.SubprocessError:
            out.close()
            try:
                info = path.lstat()
                if info.st_size == 0 and os.path.samestat(created, info):
                    path.unlink()
            except OSError:
                pass
            raise


def _new_config(path: Path):
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
    )
    return os.fdopen(fd, "wb")


def _read_private(path: Path) -> bytes:
    before = _file_info(path)
    if os.name == "nt":
        _windows_private(path, _windows_sid())
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not os.path.samestat(before, os.fstat(file.fileno())):
            raise ValueError("The bridge configuration changed while opening it.")
        raw = file.read(1025)
    if len(raw) > 1024:
        raise ValueError("Invalid bridge configuration.")
    return raw


def load_pairing(path: Path) -> Pairing:
    value = json.loads(_read_private(path))
    if type(value) is not dict or set(value) != {"device_id", "token"}:
        raise ValueError("Invalid bridge configuration.")
    device_id, token = value["device_id"], value["token"]
    if not isinstance(device_id, str) or str(UUID(device_id, version=4)) != device_id:
        raise ValueError("Invalid bridge device ID.")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid bridge pairing token.")
    return Pairing(device_id, token)


def booth_pairing_path(profile: Path | None) -> Path:
    """Use the same per-user directory as the installed KaraBooth CLI."""
    if profile is None:
        if os.name == "nt":
            base = Path(
                os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming"
            )
        elif sys.platform == "darwin":
            base = Path.home() / "Library" / "Application Support"
        else:
            base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
            if not base.is_absolute():
                raise ValueError("XDG_CONFIG_HOME must be an absolute path.")
        profile = base / BOOTH_PROFILE_NAME
    return profile.expanduser().absolute() / BOOTH_PAIRING_FILE


def register_pairing(path: Path, pairing: Pairing, endpoint: str) -> None:
    """Atomically update the owner-only pairing descriptor read by KaraBooth."""
    profile = path.parent.lstat()
    is_reparse = getattr(profile, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
    )
    if (
        not stat.S_ISDIR(profile.st_mode)
        or is_reparse
        or (
            os.name != "nt"
            and (profile.st_uid != os.getuid() or profile.st_mode & 0o022)
        )
    ):
        raise ValueError(
            "Use an existing, owner-controlled KaraBooth profile directory."
        )
    try:
        _file_info(path)
    except FileNotFoundError:
        pass
    else:
        if os.name == "nt":
            _windows_private(path, _windows_sid())
    pending = path.with_name(f".home-assistant-{secrets.token_hex(12)}.tmp")
    data = {
        "device_id": pairing.device_id,
        "endpoint": endpoint,
        "token": pairing.token,
    }
    _write_private(pending, json.dumps(data).encode("ascii") + b"\n")
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def pairing_details(path: Path, pairing: Pairing, show_token: bool) -> dict:
    """Read the saved endpoint for this pairing and redact its token by default."""
    endpoint = None
    try:
        value = json.loads(_read_private(path))
    except FileNotFoundError:
        pass
    else:
        if (
            isinstance(value, dict)
            and value.get("device_id") == pairing.device_id
            and isinstance(value.get("token"), str)
            and compare_digest(
                value["token"].encode("utf-8"), pairing.token.encode("ascii")
            )
            and isinstance(value.get("endpoint"), str)
        ):
            endpoint = value["endpoint"]
    result = {"device_id": pairing.device_id, "endpoint": endpoint}
    if show_token:
        result["token"] = pairing.token
    return result


def _text(value) -> str | None:
    return value[:255] if isinstance(value, str) and value else None


def valid_slug(value) -> bool:
    return (
        isinstance(value, str) and bool(SLUG.fullmatch(value)) and value not in RESERVED
    )


def project_room(room: dict) -> dict:
    state, available, slug = room.get("state"), room.get("available"), room.get("slug")
    if state not in ROOM_STATES or type(available) is not bool:
        raise HostError("invalid-response")
    slug = slug if valid_slug(slug) else None
    expected = f"https://queue.thepropervolume.com/{slug}" if slug else None
    return {
        "state": state,
        "available": available,
        "slug": slug,
        "join_url": expected if room.get("joinUrl") == expected else None,
    }


def project_queue(value: dict) -> dict:
    requests = value.get("requests")
    truncated = value.get("truncated")
    if (
        not isinstance(requests, list)
        or len(requests) > 100
        or type(truncated) is not bool
    ):
        raise HostError("invalid-response")
    counts = {"queued": 0, "pending": 0}
    for row in requests:
        if type(row) is not dict or row.get("status") not in counts:
            raise HostError("invalid-response")
        counts[row["status"]] += 1
    return {**counts, "truncated": truncated}


def project_playback(state: dict) -> dict:
    result = {"status": "idle", "title": None, "artist": None, "singer": None}
    playback = state.get("playback")
    if playback is None:
        return result
    status = playback.get("status") if isinstance(playback, dict) else None
    if status not in {"playing", "paused"}:
        raise HostError("invalid-response")
    result["status"] = status
    request = _find(state, "requests", playback.get("requestId"))
    if not request:
        return result
    track = _find(state, "versions", request.get("versionId"))
    result["title"], result["artist"] = (
        _text(track.get("title")),
        _text(track.get("artist")),
    )
    names = [
        name
        for field in ("singerId", "coSingerId")
        if (name := _text(_find(state, "singers", request.get(field)).get("name")))
    ]
    result["singer"] = _text(" & ".join(names))
    return result


def _find(state: dict, key: str, item_id) -> dict:
    values = state.get(key)
    if not isinstance(item_id, str) or not isinstance(values, list):
        return {}
    return next(
        (
            entry
            for entry in values
            if type(entry) is dict and entry.get("id") == item_id
        ),
        {},
    )


class BoothCLI:
    def __init__(self, executable: str, profile_dir: Path | None = None) -> None:
        self.args = [executable, "--json"]
        if profile_dir is not None:
            self.args += ["--profile-dir", str(profile_dir)]

    def call(self, *command: str, timeout: float = CLI_TIMEOUT) -> tuple[dict, dict]:
        try:
            reply = subprocess.run(
                [*self.args, *command],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise HostError("unavailable") from error
        if reply.returncode:
            known = {3: "not-running", 4: "local-access", 6: "unsupported"}
            code = known.get(reply.returncode)
            if code is None and len(reply.stderr) <= 4096:
                try:
                    error_code = json.loads(reply.stderr)["error"]["code"]
                    if error_code in {"response-too-large", "busy", "invalid-request"}:
                        code = error_code
                except TypeError, KeyError, ValueError, UnicodeError:
                    pass
            raise HostError(code or "unavailable")
        try:
            if len(reply.stdout) > MAX_FRAME_BYTES + 1024:
                raise ValueError
            envelope = json.loads(reply.stdout)
            instance, result = envelope["instance"], envelope["result"]
            if (
                envelope["ok"] is not True
                or type(instance) is not dict
                or type(result) is not dict
            ):
                raise ValueError
            if set(instance) != {"pid", "instanceId", "profileId"}:
                raise ValueError
        except (TypeError, KeyError, ValueError, UnicodeError) as error:
            raise HostError("invalid-response") from error
        return instance, result


def screen_target(raw: str) -> tuple[str, int]:
    try:
        url = urlsplit(raw)
        host = IPv4Address(url.hostname or "")
        port = url.port
    except ValueError as error:
        raise ValueError("Use the private IPv4 Singer Screen stream URL.") from error
    if (
        url.scheme != "http"
        or url.netloc != f"{host}:{port}"
        or not port
        or url.path != "/stream"
        or url.query
        or url.fragment
        or not (
            host == IPv4Address("127.0.0.1") or any(host in net for net in LAN_NETWORKS)
        )
    ):
        raise ValueError(
            "Use http://PRIVATE-IP:PORT/stream from KaraBooth's LAN Singer Screen."
        )
    return str(host), port


def screen_frame(target: tuple[str, int]) -> bytes:
    connection = HTTPConnection(*target, timeout=3.0)
    start = b"--tpv-singer-frame\r\nContent-Type: image/jpeg\r\n\r\n"
    end = b"\r\n--tpv-singer-frame\r\n"
    data = bytearray()
    deadline = time.monotonic() + 4
    try:
        connection.request("GET", "/stream")
        with connection.getresponse() as response:
            if (
                response.status != 200
                or response.getheader("Content-Type")
                != "multipart/x-mixed-replace; boundary=tpv-singer-frame"
            ):
                raise HostError("screen-unavailable")
            while time.monotonic() < deadline and len(data) <= MAX_FRAME_BYTES + len(
                start
            ) + len(end):
                chunk = response.read1(
                    min(65536, MAX_FRAME_BYTES + len(start) + len(end) + 1 - len(data))
                )
                if not chunk:
                    break
                offset = max(len(start), len(data) - len(end) + 1)
                data.extend(chunk)
                if not start.startswith(data[: len(start)]):
                    break
                boundary = data.find(end, offset)
                if boundary != -1:
                    image = bytes(data[len(start) : boundary])
                    if (
                        len(image) <= MAX_FRAME_BYTES
                        and image.startswith(b"\xff\xd8")
                        and image.endswith(b"\xff\xd9")
                    ):
                        return image
                    break
    except (OSError, HTTPException) as error:
        raise HostError("screen-unavailable") from error
    finally:
        connection.close()
    raise HostError("screen-unavailable")


class Bridge:
    def __init__(
        self, pairing: Pairing, cli: BoothCLI, screen: tuple[str, int] | None
    ) -> None:
        self.pairing = pairing
        self.cli = cli
        self.screen = screen
        self.room_lock = threading.Lock()
        self.status_lock = threading.Lock()

    def status(self) -> dict:
        if not self.status_lock.acquire(blocking=False):
            raise HostError("busy")
        try:
            return self._status()
        finally:
            self.status_lock.release()

    def _status(self) -> dict:
        offline = {
            "api_version": VERSION,
            "device_id": self.pairing.device_id,
            "host_online": False,
            "kara_booth_version": None,
            "room": None,
            "queue": None,
            "playback": None,
            "screen_configured": self.screen is not None,
        }
        end = time.monotonic() + 10
        try:
            instance, capabilities = self.cli.call("status")
        except HostError as error:
            if error.code == "not-running":
                return offline
            raise
        if capabilities.get("apiVersion") != 1 or not isinstance(
            capabilities.get("reads"), list
        ):
            raise HostError("invalid-response")

        state = {
            **offline,
            "host_online": True,
            "kara_booth_version": _text(capabilities.get("applicationVersion")),
        }
        reads = (
            ("room", ("room", "status"), project_room),
            ("queue", ("queue",), project_queue),
            ("state", ("state",), project_playback),
        )
        for declared, args, project in reads:
            time_left = min(CLI_TIMEOUT, end - time.monotonic())
            if declared not in capabilities["reads"] or time_left < 0.1:
                continue
            try:
                observed, response = self.cli.call(*args, timeout=time_left)
                if observed != instance:
                    return offline
                state["playback" if declared == "state" else declared] = project(
                    response
                )
            except HostError as error:
                if error.code == "not-running":
                    return offline
                # A large library can exceed the owner API's raw-state limit.
                # The other entities still receive the independently bounded projections.
                if error.code not in {
                    "response-too-large",
                    "unsupported",
                    "unavailable",
                    "busy",
                }:
                    raise
        return state

    def apply_room_request(self, body: object) -> None:
        if type(body) is not dict or body.get("action") not in ("start", "stop"):
            raise HostError("invalid-request")
        if set(body) != {"action"} and not (
            set(body) == {"action", "slug"}
            and body["action"] == "start"
            and valid_slug(body["slug"])
        ):
            raise HostError("invalid-request")
        self.set_room(body["action"], body.get("slug"))

    def set_room(self, action: str, slug: str | None) -> None:
        if not self.room_lock.acquire(blocking=False):
            raise HostError("busy")
        try:
            instance, current = self.cli.call("room", "status", timeout=4)
            room = project_room(current)
            if action == "start" and not room["available"]:
                raise HostError("room-unavailable")
            if action == "start" and room["state"] in {
                "online",
                "starting",
                "reconnecting",
            }:
                if slug is not None and slug != room["slug"]:
                    raise HostError("busy")
                return
            if action == "stop" and room["state"] in {"stopped", "stopping"}:
                return
            if room["state"] in {"starting", "stopping"}:
                raise HostError("busy")
            arguments = ("room", action) if slug is None else ("room", action, slug)
            acted_instance, _ = self.cli.call(*arguments, timeout=5)
            if acted_instance != instance:
                raise HostError("unavailable")
        finally:
            self.room_lock.release()


class BridgeHTTPServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], bridge: Bridge) -> None:
        self.bridge = bridge
        self.slots = threading.BoundedSemaphore(4)
        super().__init__(address, BridgeHandler)

    def process_request(self, request, client_address) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, _request, _client_address) -> None:
        # Network disconnects and exceptions must not disclose local paths or tokens.
        pass


class BridgeHandler(BaseHTTPRequestHandler):
    server: BridgeHTTPServer
    server_version = "KaraBoothBridge/1"
    sys_version = ""

    def setup(self) -> None:
        self.request.settimeout(4)
        super().setup()

    def log_message(self, _format, *_args) -> None:
        pass

    def respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, status: int, value: dict) -> None:
        self.respond(status, json.dumps(value).encode("utf-8"), "application/json")

    def authorized(self) -> bool:
        if any(
            header in self.headers
            for header in ("Origin", "Sec-Fetch-Site", "Transfer-Encoding")
        ):
            self.reply(HTTPStatus.FORBIDDEN, {"error": "request-denied"})
            return False
        auth = self.headers.get_all("Authorization", [])
        if (
            len(auth) != 1
            or not auth[0].isascii()
            or not compare_digest(auth[0], f"Bearer {self.server.bridge.pairing.token}")
        ):
            self.reply(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self) -> None:
        if not self.authorized():
            return
        if self.headers.get_all("Content-Length", []) not in ([], ["0"]):
            self.reply(HTTPStatus.BAD_REQUEST, {"error": "invalid-request"})
            return
        try:
            if self.path == "/v1/status":
                self.reply(HTTPStatus.OK, self.server.bridge.status())
            elif self.path == "/v1/screen" and self.server.bridge.screen is not None:
                self.respond(
                    HTTPStatus.OK, screen_frame(self.server.bridge.screen), "image/jpeg"
                )
            else:
                self.reply(HTTPStatus.NOT_FOUND, {"error": "not-found"})
        except HostError as error:
            self.reply(HTTPStatus.SERVICE_UNAVAILABLE, {"error": error.code})

    def do_POST(self) -> None:
        if not self.authorized():
            return
        if self.path != "/v1/room":
            self.reply(HTTPStatus.NOT_FOUND, {"error": "not-found"})
            return
        lengths = self.headers.get_all("Content-Length", [])
        try:
            if (
                len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,3}", lengths[0])
                or not 0 < int(lengths[0]) <= 128
                or self.headers.get_content_type() != "application/json"
                or "Content-Encoding" in self.headers
            ):
                raise ValueError
            body = json.loads(self.rfile.read(int(lengths[0])))
        except ValueError, UnicodeError, OSError:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": "invalid-request"})
            return
        try:
            self.server.bridge.apply_room_request(body)
        except HostError as error:
            status = {
                "busy": HTTPStatus.CONFLICT,
                "invalid-request": HTTPStatus.BAD_REQUEST,
            }.get(error.code, HTTPStatus.SERVICE_UNAVAILABLE)
            self.reply(status, {"error": error.code})
        else:
            self.reply(HTTPStatus.OK, {"accepted": True})


def _checked_password(password: str) -> str:
    if (
        not password
        or len(password.encode("utf-8")) > 1024
        or any(mark in password for mark in "\r\n\0")
    ):
        raise ValueError("Enter a single, nonempty MQTT password.")
    return password


def _mqtt_context(args, bridge: Bridge, parser: argparse.ArgumentParser):
    if not args.mqtt_broker:
        if any(
            (
                args.mqtt_port,
                args.mqtt_user,
                args.mqtt_ca,
                args.mqtt_password_file,
                args.mqtt_plain,
                args.mqtt_read_only,
                args.mqtt_share_playback_details,
            )
        ):
            parser.error("Provide --mqtt-broker to enable MQTT.")
        return nullcontext()
    port = 8883 if args.mqtt_port is None else args.mqtt_port
    if not 1 <= port <= 65535 or not args.mqtt_user:
        parser.error("MQTT requires --mqtt-user and a valid broker port.")
    if args.mqtt_plain and (args.mqtt_broker != "127.0.0.1" or args.mqtt_ca):
        parser.error(
            "Plaintext MQTT is only available on literal 127.0.0.1 without a TLS CA."
        )
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", args.mqtt_broker):
        parser.error(
            "Enter the broker hostname or IPv4 address without a URL scheme or port."
        )
    try:
        if __package__:
            from .karabooth_mqtt import MQTTBridge
        else:
            from karabooth_mqtt import MQTTBridge
    except ImportError:
        parser.error("Install paho-mqtt with bridge/requirements-mqtt.txt.")
    password = (
        _read_private(args.mqtt_password_file.expanduser().absolute()).decode("utf-8")
        if args.mqtt_password_file
        else getpass.getpass("MQTT bridge password: ")
    )
    return MQTTBridge(
        bridge,
        bridge.pairing.device_id,
        host=args.mqtt_broker,
        port=port,
        username=args.mqtt_user,
        password=_checked_password(password),
        ca_file=args.mqtt_ca,
        plain=args.mqtt_plain,
        share_playback_details=args.mqtt_share_playback_details,
        read_only=args.mqtt_read_only,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    steps = parser.add_subparsers(dest="command", required=True)
    init = steps.add_parser("init", help="create a private pairing configuration")
    pairing_info = steps.add_parser(
        "pairing", help="show saved bridge connection details"
    )
    pairing_info.add_argument(
        "--show-token",
        action="store_true",
        help="include the bridge token in the output",
    )
    mqtt_password = steps.add_parser(
        "mqtt-password", help="store a private MQTT broker password"
    )
    mqtt_password.add_argument("--file", type=Path, required=True)
    serve = steps.add_parser(
        "serve", help="run the paired bridge as the KaraBooth desktop user"
    )
    for step in (init, pairing_info, serve):
        step.add_argument("--config", type=Path, required=True)
    serve.add_argument("--cli", help="path to the installed karabooth-cli")
    for step in (pairing_info, serve):
        step.add_argument(
            "--profile-dir",
            type=Path,
            help="KaraBooth profile directory, if overridden",
        )
    serve.add_argument("--listen", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=PORT)
    serve.add_argument("--certfile", type=Path)
    serve.add_argument("--keyfile", type=Path)
    serve.add_argument(
        "--bridge-url",
        help="HTTPS origin using the certificate hostname and listener port",
    )
    serve.add_argument(
        "--discover",
        action="store_true",
        help="announce the HTTPS listener on the LAN using mDNS",
    )
    serve.add_argument(
        "--register-with-booth",
        action="store_true",
        help="save connection details for the owner API and CLI",
    )
    serve.add_argument(
        "--mqtt-broker", help="MQTT 5 broker hostname; enable publish and control"
    )
    serve.add_argument("--mqtt-port", type=int, help="MQTT port, default 8883")
    serve.add_argument(
        "--mqtt-user", help="dedicated broker account for this KaraBooth device"
    )
    serve.add_argument(
        "--mqtt-ca",
        type=Path,
        help="custom trusted certificate authority for the broker",
    )
    serve.add_argument(
        "--mqtt-password-file", type=Path, help="owner-only file from mqtt-password"
    )
    serve.add_argument(
        "--mqtt-plain",
        action="store_true",
        help="allow plaintext MQTT only on literal loopback",
    )
    serve.add_argument(
        "--mqtt-share-playback-details",
        action="store_true",
        help="include title, artist and singer in retained MQTT status",
    )
    serve.add_argument(
        "--mqtt-read-only",
        action="store_true",
        help="publish MQTT discovery and status without remote room control",
    )
    serve.add_argument(
        "--screen-url",
        type=screen_target,
        help="optional LAN Singer Screen /stream URL",
    )
    args = parser.parse_args()

    try:
        if args.command == "mqtt-password":
            path = args.file.expanduser().absolute()
            password = _checked_password(getpass.getpass("MQTT bridge password: "))
            _write_private(path, password.encode("utf-8"))
            print("Saved the MQTT password to its private file.")
            return
        config = args.config.expanduser().absolute()
        if args.command == "init":
            pairing = init_pairing(config)
            print(f"Bridge device ID: {pairing.device_id}")
            print(f"Bridge token (enter once in Home Assistant): {pairing.token}")
            return
        if args.command == "pairing":
            print(
                json.dumps(
                    pairing_details(
                        booth_pairing_path(args.profile_dir),
                        load_pairing(config),
                        args.show_token,
                    )
                )
            )
            return
        address = IPv4Address(args.listen)
        if not 1 <= args.port <= 65535:
            parser.error("Use a port between 1 and 65535.")
        if bool(args.certfile) != bool(args.keyfile) or (
            address != IPv4Address("127.0.0.1") and not args.certfile
        ):
            parser.error(
                "Provide --certfile and --keyfile for HTTPS on a non-loopback address."
            )
        if address != IPv4Address("127.0.0.1") and not any(
            address in net for net in LAN_NETWORKS
        ):
            parser.error("Use 127.0.0.1 or the host's private LAN IPv4 address.")
        try:
            endpoint = listener_endpoint(
                args.bridge_url, address, args.port, bool(args.certfile)
            )
        except ValueError as err:
            parser.error(str(err))
        if args.discover and (args.bridge_url is None or address.is_loopback):
            parser.error(
                "LAN discovery requires a private --listen address and an HTTPS --bridge-url."
            )
        if args.register_with_booth and endpoint is None:
            parser.error("Registering an HTTPS listener requires --bridge-url.")
        cli = args.cli or shutil.which("karabooth-cli")
        if not cli:
            parser.error(
                "Install karabooth-cli or provide its executable path with --cli."
            )
        executable = Path(cli).expanduser().resolve(strict=True)
        if not executable.is_file() or (
            os.name == "nt" and executable.suffix.lower() != ".exe"
        ):
            parser.error(
                "Provide the installed CLI executable, not a shell script on Windows."
            )
        tls = None
        if args.certfile:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(args.certfile, args.keyfile)
        profile_dir = (
            args.profile_dir.expanduser().absolute() if args.profile_dir else None
        )
        bridge = Bridge(
            load_pairing(config),
            BoothCLI(str(executable), profile_dir),
            args.screen_url,
        )
        with BridgeHTTPServer((str(address), args.port), bridge) as server:
            if tls:
                server.socket = tls.wrap_socket(
                    server.socket, server_side=True, do_handshake_on_connect=False
                )
            if args.register_with_booth:
                try:
                    register_pairing(
                        booth_pairing_path(profile_dir), bridge.pairing, endpoint
                    )
                except OSError, ValueError, subprocess.SubprocessError:
                    parser.error(
                        "Could not register the bridge. Use your existing KaraBooth profile and run the bridge as the same OS user."
                    )
            scheme = "https" if tls else "http"
            print(
                f"KaraBooth bridge listening on {scheme}://{address}:{args.port}",
                flush=True,
            )
            print(f"Bridge device ID: {bridge.pairing.device_id}", flush=True)
            discovery = (
                advertise(
                    address,
                    args.port,
                    bridge.pairing.device_id,
                    endpoint,
                    bridge.pairing.token,
                )
                if args.discover
                else nullcontext()
            )
            try:
                with discovery, _mqtt_context(args, bridge, parser):
                    server.serve_forever()
            except ImportError:
                if not args.discover:
                    raise
                parser.error(
                    "Install bridge/requirements-discovery.txt to use LAN discovery."
                )
    except FileExistsError:
        parser.exit(
            1,
            "Bridge configuration already exists. Use that file or select a new path.\n",
        )
    except OSError, ValueError, EOFError, subprocess.SubprocessError:
        parser.exit(
            1,
            "Could not initialize or run the bridge. Check private configuration permissions, CLI, TLS files and port.\n",
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
