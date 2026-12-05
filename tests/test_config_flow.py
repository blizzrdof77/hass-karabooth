"""Exercise the Home Assistant pairing flow and bridge API transport."""

import hmac
from dataclasses import replace
from ipaddress import IPv4Address
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.mqtt import MqttServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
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
    CONF_CONTROL_KEY,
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
CONTROL_KEY = "c" * 43
ENDPOINT = "https://booth.example"
OFFLINE = KaraBoothStatus(DEVICE, None, False, None, None, None, False)
ZEROCONF_SERVICE = "_karabooth._tcp.local."


def mqtt_discovery_info(
    device_id: str = DEVICE, payload: str | bytes = "online"
) -> MqttServiceInfo:
    """Describe the availability message the bridge already publishes."""
    return MqttServiceInfo(
        topic=f"karabooth/v1/{device_id}/availability",
        payload=payload,
        qos=1,
        retain=True,
        subscribed_topic="karabooth/v1/+/availability",
        timestamp=0,
    )


def zeroconf_discovery_info(**overrides: str) -> ZeroconfServiceInfo:
    """Describe a LAN advertisement with a hostname used for TLS."""
    address = IPv4Address("192.168.10.20")
    endpoint = f"{ENDPOINT}:48320"
    message = f"karabooth/https-discovery/v1\n{DEVICE}\n{endpoint}"
    proof = hmac.digest(INITIAL_TOKEN.encode(), message.encode(), "sha256").hex()
    return ZeroconfServiceInfo(
        ip_address=address,
        ip_addresses=[address],
        port=48320,
        hostname="booth.local.",
        type=ZEROCONF_SERVICE,
        name=f"KaraBooth {DEVICE}.{ZEROCONF_SERVICE}",
        properties={
            "api": "1",
            "device_id": DEVICE,
            "endpoint": endpoint,
            "proof": proof,
            **overrides,
        },
    )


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
    assert result["step_id"] == "mqtt_setup"
    assert result["description_placeholders"] == {
        "mqtt_setup_url": "https://my.home-assistant.io/redirect/config_flow_start/?domain=mqtt"
    }
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "mqtt_setup"
    assert result["errors"] == {"base": "mqtt_not_configured"}
    MockConfigEntry(domain="mqtt").add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "mqtt"


async def test_mqtt_onboarding_can_switch_to_https(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """The new setup prompt leaves HTTPS available without setting up MQTT."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "mqtt"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"use_https": True}
    )
    assert result["step_id"] == "https"
    assert not hass.config_entries.async_entries("mqtt")


async def test_mqtt_discovery_needs_confirmation_and_fresh_state(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MQTT discovers the configured bridge without needing an HTTP secret."""
    MockConfigEntry(domain="mqtt").add_to_hass(hass)
    monkeypatch.setattr(
        "custom_components.karabooth.config_flow.KaraBoothConfigFlow._async_read_mqtt_status",
        AsyncMock(return_value=OFFLINE),
    )
    validate = AsyncMock(return_value=OFFLINE, side_effect=KaraBoothConnectionError())
    monkeypatch.setattr(
        "custom_components.karabooth.config_flow.KaraBoothConfigFlow._async_validate_mqtt",
        validate,
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_MQTT},
        data=mqtt_discovery_info(payload=b"online"),
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "mqtt_discovery_confirm"
    assert result["description_placeholders"] == {"name": f"KaraBooth ({DEVICE[:8]})"}
    assert result["data_schema"] is None
    validate.assert_not_awaited()
    get_status.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "mqtt_cannot_connect"}
    validate.assert_awaited_once_with(DEVICE, "", "")
    validate.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == DEVICE
    assert result["data"] == {CONF_TRANSPORT: TRANSPORT_MQTT}
    get_status.assert_not_awaited()

    duplicate = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zeroconf_discovery_info(),
    )
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"


async def test_two_mqtt_bridges_keep_separate_discovery_names_and_keys(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Named discovery flows, config entries, and optional keys are per UUID."""
    MockConfigEntry(domain="mqtt").add_to_hass(hass)
    statuses = {
        DEVICE: replace(OFFLINE, device_name="KaraBooth on Living Room", control_key_required=True),
        SECOND_DEVICE: replace(OFFLINE, device_id=SECOND_DEVICE, device_name="KaraBooth on Loft"),
    }
    monkeypatch.setattr(
        "custom_components.karabooth.config_flow.KaraBoothConfigFlow._async_read_mqtt_status",
        AsyncMock(side_effect=statuses.__getitem__),
    )
    flow = hass.config_entries.flow
    first = await flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_MQTT}, data=mqtt_discovery_info()
    )
    second = await flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_MQTT},
        data=mqtt_discovery_info(SECOND_DEVICE),
    )
    assert first["description_placeholders"] == {"name": statuses[DEVICE].device_name}
    assert second["description_placeholders"] == {"name": statuses[SECOND_DEVICE].device_name}
    assert (
        first["data_schema"].schema[CONF_CONTROL_KEY].serialize()["selector"]["text"]["type"]
        == "password"
    )
    assert second["data_schema"] is None
    invalid = await flow.async_configure(first["flow_id"], {CONF_CONTROL_KEY: "short"})
    assert invalid["errors"] == {CONF_CONTROL_KEY: "invalid_control_key"}
    first = await flow.async_configure(first["flow_id"], {CONF_CONTROL_KEY: CONTROL_KEY})
    second = await flow.async_configure(second["flow_id"], {})
    assert first["result"].unique_id == DEVICE
    assert first["result"].title == statuses[DEVICE].device_name
    assert first["result"].options[CONF_CONTROL_KEY] == CONTROL_KEY
    assert second["result"].unique_id == SECOND_DEVICE
    assert second["result"].title == statuses[SECOND_DEVICE].device_name
    assert CONF_CONTROL_KEY not in second["result"].options
    get_status.assert_not_awaited()


@pytest.mark.parametrize(
    "message",
    [
        mqtt_discovery_info(payload="offline"),
        mqtt_discovery_info(payload="online\n"),
        mqtt_discovery_info(device_id=DEVICE.upper()),
        replace(mqtt_discovery_info(), topic=f"karabooth/v1/{DEVICE}/status"),
    ],
)
async def test_mqtt_discovery_ignores_invalid_availability(
    hass: HomeAssistant, enable_custom_integrations: None, message: MqttServiceInfo
) -> None:
    """Accept only an online payload in a canonical device availability topic."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_MQTT}, data=message
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_discovery_info"


async def test_zeroconf_prompts_before_authenticating_discovered_origin(
    hass: HomeAssistant, enable_custom_integrations: None, get_status: AsyncMock
) -> None:
    """Discovery selects the origin but the user supplies its secret explicitly."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zeroconf_discovery_info(),
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "https_discovery_confirm"
    assert result["description_placeholders"] == {"endpoint": f"{ENDPOINT}:48320"}
    assert list(result["data_schema"].schema) == [CONF_TOKEN]
    assert (
        result["data_schema"].schema[CONF_TOKEN].serialize()["selector"]["text"]["type"]
        == "password"
    )
    get_status.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: REPLACEMENT_TOKEN}
    )
    assert result["errors"] == {"base": "discovery_token_mismatch"}
    get_status.assert_not_awaited()

    get_status.return_value = replace(OFFLINE, device_id=SECOND_DEVICE)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: INITIAL_TOKEN}
    )
    assert result["errors"] == {"base": "discovery_wrong_device"}
    get_status.return_value = OFFLINE
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: INITIAL_TOKEN}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == DEVICE
    assert result["data"] == {
        CONF_ENDPOINT: f"{ENDPOINT}:48320",
        CONF_TOKEN: INITIAL_TOKEN,
    }


async def test_zeroconf_copied_proof_does_not_send_token_to_spoofed_endpoint(
    hass: HomeAssistant, enable_custom_integrations: None, get_status: AsyncMock
) -> None:
    """A forged service cannot repurpose the real proof for a different origin."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=zeroconf_discovery_info(endpoint="https://other.example:48320"),
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_TOKEN: INITIAL_TOKEN}
    )
    assert result["errors"] == {"base": "discovery_token_mismatch"}
    get_status.assert_not_awaited()


@pytest.mark.parametrize(
    "discovery_info",
    [
        zeroconf_discovery_info(api="unsupported"),
        zeroconf_discovery_info(device_id=DEVICE.upper()),
        zeroconf_discovery_info(endpoint="http://127.0.0.1:48320"),
        zeroconf_discovery_info(endpoint=f"{ENDPOINT}:48321"),
        zeroconf_discovery_info(endpoint=f"{ENDPOINT}:48320/v1/status"),
        zeroconf_discovery_info(endpoint="https://192.168.10.21:48320"),
        zeroconf_discovery_info(proof="malformed"),
        replace(zeroconf_discovery_info(), ip_address=IPv4Address("127.0.0.1")),
    ],
)
async def test_zeroconf_rejects_invalid_discovery_records(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    discovery_info: ZeroconfServiceInfo,
) -> None:
    """Drop unrecognized records and do not fetch their endpoints."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=discovery_info
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_discovery_info"
    get_status.assert_not_awaited()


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
    validate = AsyncMock(return_value=OFFLINE)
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


async def test_mqtt_control_key_can_be_changed_and_removed_in_options(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    get_status: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Update the key without displaying or discarding other options."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TRANSPORT: TRANSPORT_MQTT},
        options={"room_code": "favorite-room", CONF_CONTROL_KEY: CONTROL_KEY},
        unique_id=DEVICE,
    )
    entry.add_to_hass(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)

    form = await hass.config_entries.options.async_init(entry.entry_id)
    fields = form["data_schema"].schema
    key_field = next(field for field in fields if field.schema == CONF_CONTROL_KEY)
    assert not key_field.description
    replacement = "d" * 43
    await hass.config_entries.options.async_configure(
        form["flow_id"], {CONF_CONTROL_KEY: replacement, CONF_SHOW_MEDIA_DETAILS: True}
    )
    await hass.async_block_till_done()
    assert dict(entry.options) == {
        "room_code": "favorite-room",
        CONF_CONTROL_KEY: replacement,
        CONF_SHOW_MEDIA_DETAILS: True,
    }
    reload.assert_awaited_once_with(entry.entry_id)

    form = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        form["flow_id"], {"remove_control_key": True, CONF_SHOW_MEDIA_DETAILS: True}
    )
    await hass.async_block_till_done()
    assert CONF_CONTROL_KEY not in entry.options
    assert entry.options["room_code"] == "favorite-room"
    assert reload.await_count == 2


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
