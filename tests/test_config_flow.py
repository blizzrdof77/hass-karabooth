"""Exercise the Home Assistant pairing flow and bridge API transport."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.karabooth.api import (
    KaraBoothAuthError,
    KaraBoothClient,
    KaraBoothConnectionError,
    KaraBoothProtocolError,
    KaraBoothStatus,
    normalize_endpoint,
    parse_status,
)
from custom_components.karabooth.const import (
    CONF_DEVICE_ID,
    CONF_ENDPOINT,
    CONF_SHOW_MEDIA_DETAILS,
    CONF_TOKEN,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_MQTT,
)

DEVICE = "0df0bafc-92ee-4f54-82ed-cdb628370bbd"
SECOND_DEVICE = "859911ee-0163-410d-925a-b65c2e48f572"
INITIAL_TOKEN = "a" * 43
REPLACEMENT_TOKEN = "b" * 43
ENDPOINT = "https://booth.example"
OFFLINE = KaraBoothStatus(DEVICE, None, False, None, None, None, False)


@pytest.fixture
def get_status(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Isolate pairing from device I/O while using the real HA flow manager."""
    fetch = AsyncMock(return_value=OFFLINE)
    monkeypatch.setattr(KaraBoothClient, "async_get_status", fetch)
    monkeypatch.setattr(
        "custom_components.karabooth.async_setup_entry", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        "custom_components.karabooth.async_unload_entry", AsyncMock(return_value=True)
    )
    return fetch


async def test_pair_offline_bridge_after_auth_failure(
    hass: HomeAssistant, enable_custom_integrations: None, get_status: AsyncMock
) -> None:
    """The password can be corrected and an offline desktop does not block pairing."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "https"}
    )
    assert result["type"] is FlowResultType.FORM
    assert (
        result["data_schema"]
        .schema[
            next(
                key for key in result["data_schema"].schema if key.schema == CONF_TOKEN
            )
        ]
        .serialize()["selector"]["text"]["type"]
        == "password"
    )
    get_status.side_effect = KaraBoothAuthError()
    data = {CONF_ENDPOINT: f"{ENDPOINT}/", CONF_TOKEN: INITIAL_TOKEN}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    get_status.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == DEVICE
    assert result["data"] == {CONF_ENDPOINT: ENDPOINT, CONF_TOKEN: INITIAL_TOKEN}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=data
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_insecure_endpoint_and_invalid_token_do_not_make_network_requests(
    hass: HomeAssistant, enable_custom_integrations: None, get_status: AsyncMock
) -> None:
    """Malformed pairing data is rejected before sending credentials."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_USER},
        data={CONF_ENDPOINT: "http://192.168.1.5:48320", CONF_TOKEN: "short"},
    )
    assert result["errors"] == {
        CONF_ENDPOINT: "invalid_endpoint",
        CONF_TOKEN: "invalid_token",
    }
    get_status.assert_not_awaited()


@pytest.mark.parametrize(
    "source", [config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE]
)
async def test_reconnect_preserves_the_device_and_local_options(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    source: str,
) -> None:
    """Updating an endpoint or rotating a token retains entities and local choices."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENDPOINT: ENDPOINT, CONF_TOKEN: INITIAL_TOKEN},
        options={"room_code": "favorite-room"},
        unique_id=DEVICE,
    )
    entry.add_to_hass(hass)
    next_endpoint = ENDPOINT
    updates = {CONF_TOKEN: REPLACEMENT_TOKEN}
    if source == config_entries.SOURCE_RECONFIGURE:
        next_endpoint = "https://booth-new.example"
        updates[CONF_ENDPOINT] = next_endpoint
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": source, "entry_id": entry.entry_id},
        data=entry.data if source == config_entries.SOURCE_REAUTH else None,
    )
    if source == config_entries.SOURCE_RECONFIGURE:
        assert result["type"] is FlowResultType.MENU
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "https"}
        )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], updates)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == f"{source}_successful"
    assert entry.unique_id == DEVICE
    assert dict(entry.options) == {"room_code": "favorite-room"}
    assert dict(entry.data) == {
        CONF_ENDPOINT: next_endpoint,
        CONF_TOKEN: REPLACEMENT_TOKEN,
    }


async def test_reconfigure_refuses_different_bridge(
    hass: HomeAssistant, enable_custom_integrations: None, get_status: AsyncMock
) -> None:
    """A new bridge ID cannot silently replace the existing device."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENDPOINT: ENDPOINT, CONF_TOKEN: INITIAL_TOKEN},
        unique_id=DEVICE,
    )
    entry.add_to_hass(hass)
    get_status.return_value = replace(OFFLINE, device_id=SECOND_DEVICE)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "https"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_ENDPOINT: "https://other.example", CONF_TOKEN: REPLACEMENT_TOKEN},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert entry.data[CONF_TOKEN] == INITIAL_TOKEN


async def test_mqtt_pairing_requires_a_configured_broker(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Guide users to Home Assistant's broker configuration."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "mqtt"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE_ID: DEVICE}
    )
    assert result["errors"] == {"base": "mqtt_not_configured"}


async def test_switch_transport_keeps_the_same_device(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured HTTPS bridge can switch to MQTT with the same UUID."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENDPOINT: ENDPOINT, CONF_TOKEN: INITIAL_TOKEN},
        options={"room_code": "favorite-room"},
        unique_id=DEVICE,
    )
    entry.add_to_hass(hass)
    MockConfigEntry(domain="mqtt").add_to_hass(hass)
    validate = AsyncMock()
    monkeypatch.setattr(
        "custom_components.karabooth.config_flow.KaraBoothConfigFlow._async_validate_mqtt",
        validate,
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "mqtt"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE_ID: DEVICE}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    validate.assert_awaited_once_with(DEVICE, "", "")
    assert dict(entry.data) == {CONF_TRANSPORT: TRANSPORT_MQTT}
    assert dict(entry.options) == {"room_code": "favorite-room"}
    assert entry.unique_id == DEVICE


async def test_media_privacy_option_preserves_qr_and_room_choices(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Privacy consent remains a separate, deliberate HA setting."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ENDPOINT: ENDPOINT, CONF_TOKEN: INITIAL_TOKEN},
        options={
            "room_code": "favorite-room",
            "qr_destination": "https://example.com/",
        },
        unique_id=DEVICE,
    )
    entry.add_to_hass(hass)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert form["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_SHOW_MEDIA_DETAILS: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == {
        "room_code": "favorite-room",
        "qr_destination": "https://example.com/",
        CONF_SHOW_MEDIA_DETAILS: True,
    }


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:48320",
        "http://127.0.0.1",
        "http://127.0.0.2:48320",
        "https://user:password@booth.example",
        "https://booth.example/v1/status",
        "https://booth.example/?",
        "https://booth.example/#",
        "https://booth.example:65536",
        "https://127.0.0.1%2f.example",
    ],
)
def test_reject_unsupported_endpoint(endpoint: str) -> None:
    """Only an HTTPS origin or a literal forwarded loopback port is accepted."""
    with pytest.raises(ValueError):
        normalize_endpoint(endpoint)


def wire_status() -> dict:
    """Return a canonical online bridge status."""
    return {
        "api_version": 1,
        "device_id": DEVICE,
        "kara_booth_version": "0.10.31",
        "host_online": True,
        "room": {
            "available": True,
            "state": "online",
            "slug": "test-room",
            "join_url": "https://queue.thepropervolume.com/test-room",
        },
        "queue": {"queued": 5, "pending": 2, "truncated": False},
        "playback": {
            "status": "paused",
            "title": "Example",
            "artist": "Artist",
            "singer": "Singer",
        },
        "screen_configured": True,
    }


def test_status_refuses_wrong_types_and_untrusted_public_qr() -> None:
    """Malformed values cannot become entity states or a room QR."""
    status = wire_status()
    assert parse_status(status).room.join_url == status["room"]["join_url"]
    status["room"]["join_url"] = "https://other.example/test-room"
    with pytest.raises(KaraBoothProtocolError):
        parse_status(status)
    status = wire_status()
    status["queue"]["queued"] = True
    with pytest.raises(KaraBoothProtocolError):
        parse_status(status)


@pytest.mark.enable_socket
async def test_real_http_transport_bounds_and_denies_redirects() -> None:
    """The async client sends a dedicated bearer and leaves redirects untouched."""
    mode = "normal"
    received = []

    async def status(request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == f"Bearer {INITIAL_TOKEN}"
        if mode == "redirect":
            raise web.HTTPFound("/unexpected")
        if mode == "oversize":
            return web.Response(content_type="application/json", body=b"x" * 65537)
        return web.json_response(wire_status())

    async def room(request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == f"Bearer {INITIAL_TOKEN}"
        received.append(await request.json())
        return web.json_response({"accepted": True}, status=202)

    async def screen(request: web.Request) -> web.StreamResponse:
        assert request.headers["Authorization"] == f"Bearer {INITIAL_TOKEN}"
        if mode == "unavailable":
            raise web.HTTPServiceUnavailable
        return web.Response(content_type="image/jpeg", body=b"\xff\xd8\xff\xd9")

    async def unexpected(request: web.Request) -> web.StreamResponse:
        received.append("redirect followed")
        return web.Response()

    app = web.Application()
    app.router.add_get("/v1/status", status)
    app.router.add_post("/v1/room", room)
    app.router.add_get("/v1/screen", screen)
    app.router.add_get("/unexpected", unexpected)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        async with ClientSession() as session:
            client = KaraBoothClient(session, f"http://127.0.0.1:{port}", INITIAL_TOKEN)
            assert (await client.async_get_status()).device_id == DEVICE
            await client.async_set_room("start", slug="test-room")
            assert received == [{"action": "start", "slug": "test-room"}]
            assert await client.async_get_screen() == b"\xff\xd8\xff\xd9"
            mode = "unavailable"
            assert await client.async_get_screen() is None
            mode = "redirect"
            with pytest.raises(KaraBoothConnectionError):
                await client.async_get_status()
            assert received == [{"action": "start", "slug": "test-room"}]
            mode = "oversize"
            with pytest.raises(KaraBoothProtocolError):
                await client.async_get_status()
    finally:
        await runner.cleanup()
