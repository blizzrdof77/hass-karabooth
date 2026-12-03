"""Tests for the desktop companion's public surface and Booth projections."""

import base64
import json
import os
import threading
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address

import pytest

from bridge.karabooth_bridge import (
    Bridge,
    BridgeHTTPServer,
    HostError,
    Pairing,
    booth_pairing_path,
    init_pairing,
    load_pairing,
    pairing_details,
    project_playback,
    register_pairing,
    screen_frame,
    screen_target,
)
from bridge.karabooth_discovery import listener_endpoint

PAIR = Pairing("fc81d0a8-c27f-428a-a33c-a5da0faff080", "t" * 43)
INSTANCE = {"pid": 23, "profileId": "local-profile", "instanceId": "current"}
ROOM = {
    "available": True,
    "state": "online",
    "slug": "karaoke-night",
    "joinUrl": "https://queue.thepropervolume.com/karaoke-night",
    "privateAccess": "owner-only",
}
_JPEG = b"\xff\xd8" + base64.b64decode("AQIDBA==") + b"\xff\xd9"


class FakeBooth:
    def __init__(self, *, stopped=False, oversized=False, restarted=False):
        self.stopped = stopped
        self.oversized = oversized
        self.restarted = restarted
        self.room = ROOM.copy()
        self.actions = []

    def call(self, *command, timeout=0):
        if self.stopped:
            raise HostError("not-running")
        if command == ("status",):
            return INSTANCE, {
                "apiVersion": 1,
                "applicationVersion": "0.10.31",
                "reads": ["room", "queue", "state"],
            }
        if command == ("room", "status"):
            return {**INSTANCE, "pid": 32} if self.restarted else INSTANCE, self.room
        if command == ("queue",):
            return INSTANCE, {
                "requests": [
                    {"status": "queued", "id": "private-id"},
                    {"status": "pending", "singer": "Private Name"},
                ],
                "truncated": False,
            }
        if command == ("state",) and self.oversized:
            raise HostError("response-too-large")
        if command == ("state",):
            return INSTANCE, {"playback": None, "notes": "private notes"}
        self.actions.append(command)
        return INSTANCE, self.room


@contextmanager
def serving(server):
    with server:
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        worker.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            worker.join(timeout=5)


def request(address, method, path, *, token=PAIR.token, body=None, headers=None):
    header = {"Authorization": f"Bearer {token}"} if token else {}
    if body is not None:
        header["Content-Type"] = "application/json"
    header.update(headers or {})
    conn = HTTPConnection(*address, timeout=5)
    try:
        conn.request(
            method, path, json.dumps(body) if body is not None else None, header
        )
        with conn.getresponse() as response:
            return response.status, response.headers, response.read()
    finally:
        conn.close()


def test_config_is_stable_and_exclusive(tmp_path):
    path = tmp_path / "pairing.json"
    first = init_pairing(path)
    assert load_pairing(path) == first
    assert len(first.token) == 43
    with pytest.raises(FileExistsError):
        init_pairing(path)
    assert load_pairing(path) == first
    if os.name != "nt":
        path.chmod(0o644)
        with pytest.raises(ValueError, match="mode 0600"):
            load_pairing(path)


def test_saved_pairing_connection_details_are_private_and_identity_bound(tmp_path):
    descriptor = booth_pairing_path(tmp_path)
    assert descriptor == tmp_path / "home-assistant.json"
    assert pairing_details(descriptor, PAIR, False) == {
        "device_id": PAIR.device_id,
        "endpoint": None,
    }
    register_pairing(descriptor, PAIR, "http://127.0.0.1:48320")
    assert pairing_details(descriptor, PAIR, False) == {
        "device_id": PAIR.device_id,
        "endpoint": "http://127.0.0.1:48320",
    }
    register_pairing(descriptor, PAIR, "https://booth.example.test:48320")
    assert pairing_details(descriptor, PAIR, True) == {
        "device_id": PAIR.device_id,
        "endpoint": "https://booth.example.test:48320",
        "token": PAIR.token,
    }
    other = Pairing(PAIR.device_id, "a" * 43)
    assert pairing_details(descriptor, other, True) == {
        "device_id": PAIR.device_id,
        "endpoint": None,
        "token": other.token,
    }
    if os.name != "nt":
        assert descriptor.stat().st_mode & 0o777 == 0o600
        descriptor.chmod(0o644)
        with pytest.raises(ValueError):
            register_pairing(descriptor, PAIR, "http://127.0.0.1:48320")


def test_bridge_origin_for_https_discovery_agrees_with_the_listener():
    address = IPv4Address("192.168.1.20")
    assert listener_endpoint(None, IPv4Address("127.0.0.1"), 48320, False) == (
        "http://127.0.0.1:48320"
    )
    assert listener_endpoint(None, address, 48320, True) is None
    assert listener_endpoint(
        "https://BOOTH.example.test:48320/", address, 48320, True
    ) == ("https://booth.example.test:48320")
    for invalid in (
        "http://booth.example.test:48320",
        "https://192.168.1.21:48320",
        "https://booth.example.test:48321",
        "https://booth.example.test:48320/v1",
        "https://secret@booth.example.test:48320",
        "https://booth.example.test:48320?",
    ):
        with pytest.raises(ValueError):
            listener_endpoint(invalid, address, 48320, True)


def test_validated_observation_omits_private_upstream_fields():
    bridge = Bridge(PAIR, FakeBooth(), None)
    status = bridge.status()
    assert status["device_id"] == PAIR.device_id
    assert status["room"] == {
        "available": True,
        "state": "online",
        "slug": "karaoke-night",
        "join_url": "https://queue.thepropervolume.com/karaoke-night",
    }
    assert status["queue"] == {"queued": 1, "pending": 1, "truncated": False}
    assert status["playback"]["status"] == "idle"
    assert not any(
        secret in json.dumps(status) for secret in ("private", PAIR.token, "owner-only")
    )


def test_offline_restarted_and_oversized_snapshots():
    for booth in (FakeBooth(stopped=True), FakeBooth(restarted=True)):
        status = Bridge(PAIR, booth, None).status()
        assert status["host_online"] is False
        assert status["room"] is None
        assert status["queue"] is None
    large = Bridge(PAIR, FakeBooth(oversized=True), None).status()
    assert large["host_online"] is True
    assert large["playback"] is None
    assert large["room"]["state"] == "online"
    assert large["queue"]["pending"] == 1


def test_playback_projection_keeps_only_current_public_fields():
    response = project_playback(
        {
            "playback": {"status": "paused", "requestId": "turn"},
            "requests": [
                {
                    "id": "turn",
                    "singerId": "one",
                    "coSingerId": "two",
                    "versionId": "track",
                }
            ],
            "versions": [
                {"id": "track", "artist": "Artist", "title": "Song", "notes": "private"}
            ],
            "singers": [{"id": "one", "name": "One"}, {"id": "two", "name": "Two"}],
        }
    )
    assert response == {
        "status": "paused",
        "artist": "Artist",
        "title": "Song",
        "singer": "One & Two",
    }


@pytest.mark.enable_socket
def test_bridge_http_route_authorization_and_idempotent_control():
    booth = FakeBooth()
    with serving(
        BridgeHTTPServer(("127.0.0.1", 0), Bridge(PAIR, booth, None))
    ) as address:
        assert request(address, "GET", "/v1/status", token=None)[0] == 401
        assert request(address, "GET", "/v1/status", token="wrong")[0] == 401
        assert (
            request(
                address, "GET", "/v1/status", headers={"Origin": "https://example.test"}
            )[0]
            == 403
        )
        status, headers, data = request(address, "GET", "/v1/status")
        assert (
            status,
            headers["Cache-Control"],
            json.loads(data)["room"]["state"],
        ) == (200, "no-store", "online")
        assert request(address, "GET", "/v1/settings")[0] == 404
        assert request(address, "GET", "/v1/status?raw=true")[0] == 404
        assert request(address, "GET", "/v1/screen")[0] == 404
        assert request(address, "POST", "/v1/room", body={"action": "toggle"})[0] == 400
        assert (
            request(
                address, "POST", "/v1/room", body={"action": "start", "slug": "admin"}
            )[0]
            == 400
        )
        assert request(address, "POST", "/v1/room", body={"action": "start"})[0] == 200
        assert booth.actions == []
        assert (
            request(
                address,
                "POST",
                "/v1/room",
                body={"action": "start", "slug": "other-room"},
            )[0]
            == 409
        )
        booth.room = {**booth.room, "state": "stopped"}
        assert (
            request(
                address,
                "POST",
                "/v1/room",
                body={"action": "start", "slug": "other-room"},
            )[0]
            == 200
        )
        assert booth.actions == [("room", "start", "other-room")]


@pytest.mark.parametrize(
    "url",
    [
        "https://192.168.0.4:4051/stream",
        "http://user@192.168.0.4:4051/stream",
        "http://192.168.0.4:4051/wrong",
        "http://192.168.0.4:4051/stream?x=1",
        "http://8.8.8.8:4051/stream",
        "http://booth.local:4051/stream",
    ],
)
def test_screen_binding_is_a_fixed_private_endpoint(url):
    with pytest.raises(ValueError):
        screen_target(url)


class SyntheticScreen(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        frame = (
            b"--tpv-singer-frame\r\nContent-Type: image/jpeg\r\n\r\n"
            + _JPEG
            + b"\r\n--tpv-singer-frame\r\nContent-Type: image/jpeg\r\n\r\n"
        )
        self.send_response(200)
        self.send_header(
            "Content-Type", "multipart/x-mixed-replace; boundary=tpv-singer-frame"
        )
        self.end_headers()
        self.wfile.write(frame)


@pytest.mark.enable_socket
def test_mjpeg_returns_one_authenticated_still():
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), SyntheticScreen)) as source:
        assert screen_target(f"http://127.0.0.1:{source[1]}/stream") == source
        assert screen_frame(source) == _JPEG
        with serving(
            BridgeHTTPServer(("127.0.0.1", 0), Bridge(PAIR, FakeBooth(), source))
        ) as address:
            assert request(address, "GET", "/v1/screen", token=None)[0] == 401
            status, headers, jpeg = request(address, "GET", "/v1/screen")
            assert status == 200
            assert headers["Content-Type"] == "image/jpeg"
            assert jpeg == _JPEG
