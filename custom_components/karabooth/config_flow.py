"""Set up or reconnect a KaraBooth bridge from the Home Assistant UI."""

import asyncio
import hmac
import re
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_MQTT,
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.mqtt import MqttServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .api import (
    KaraBoothAuthError,
    KaraBoothClient,
    KaraBoothError,
    KaraBoothProtocolError,
    KaraBoothStatus,
    normalize_endpoint,
    valid_bridge_id,
    valid_control_key,
    valid_token,
)
from .const import (
    CONF_CONTROL_KEY,
    CONF_DEVICE_ID,
    CONF_ENDPOINT,
    CONF_SHOW_MEDIA_DETAILS,
    CONF_TOKEN,
    CONF_TRANSPORT,
    DOMAIN,
    NAME,
    TRANSPORT_HTTPS,
    TRANSPORT_MQTT,
)

_ZEROCONF_SERVICE = "_karabooth._tcp.local."
_MQTT_SETUP_URL = "https://my.home-assistant.io/redirect/config_flow_start/?domain=mqtt"
_MQTT_DISCOVERY_STATUS_TIMEOUT = 2.0
_REMOVE_CONTROL_KEY = "remove_control_key"


def _control_key_fields(
    saved_key: str | None = None,
) -> dict[vol.Optional, TextSelector | BooleanSelector]:
    """Request a secret without showing its current value in the form."""
    fields: dict[vol.Optional, TextSelector | BooleanSelector] = {
        vol.Optional(CONF_CONTROL_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
    }
    if saved_key:
        fields[vol.Optional(_REMOVE_CONTROL_KEY, default=False)] = BooleanSelector()
    return fields


def _update_control_key(options: dict[str, Any], user_input: dict[str, Any]) -> None:
    if key := user_input.get(CONF_CONTROL_KEY):
        options[CONF_CONTROL_KEY] = key
    elif user_input.get(_REMOVE_CONTROL_KEY):
        options.pop(CONF_CONTROL_KEY, None)


class KaraBoothConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair and maintain a config entry for one bridge device."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered_endpoint: str | None = None
        self._discovery_proof: str | None = None
        self._mqtt_discovery_requires_key = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Offer the local Home Assistant playback metadata setting."""
        return KaraBoothOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a new bridge."""
        if user_input and CONF_ENDPOINT in user_input:
            return await self._async_connection_step("https", user_input)
        return self.async_show_menu(
            step_id="user", menu_options=[TRANSPORT_HTTPS, TRANSPORT_MQTT]
        )

    async def async_step_https(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect directly to the bridge's authenticated HTTP API."""
        return await self._async_connection_step(
            "https", user_input, self._reconfigure_entry()
        )

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Offer the advertised HTTPS bridge without making a request to it."""
        properties = discovery_info.properties
        device_id = properties.get("device_id")
        proof = properties.get("proof")
        if (
            discovery_info.type != _ZEROCONF_SERVICE
            or properties.get("api") != "1"
            or not valid_bridge_id(device_id)
            or not isinstance(proof, str)
            or not re.fullmatch(r"[a-f0-9]{64}", proof)
        ):
            return self.async_abort(reason="invalid_discovery_info")

        try:
            endpoint = normalize_endpoint(properties.get("endpoint"))
        except ValueError:
            return self.async_abort(reason="invalid_discovery_info")
        parsed_endpoint = urlsplit(endpoint)
        if (
            parsed_endpoint.scheme != "https"
            or (parsed_endpoint.port or 443) != discovery_info.port
            or not discovery_info.ip_address.is_private
            or discovery_info.ip_address.is_loopback
            or discovery_info.ip_address.is_unspecified
        ):
            return self.async_abort(reason="invalid_discovery_info")
        hostname = parsed_endpoint.hostname or ""
        try:
            address = ip_address(hostname)
        except ValueError:
            if hostname.rstrip(".").split(".")[-1] == "localhost":
                return self.async_abort(reason="invalid_discovery_info")
        else:
            if address not in discovery_info.ip_addresses:
                return self.async_abort(reason="invalid_discovery_info")

        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured()
        self._discovered_endpoint = endpoint
        self._discovery_proof = proof
        self.context["title_placeholders"] = {"name": NAME}
        return await self.async_step_https_discovery_confirm()

    async def async_step_https_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the user to authorize the advertised HTTPS origin."""
        return await self._async_connection_step("https_discovery_confirm", user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Offer to replace an expired or rejected token."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconnect to the paired device with a new credential."""
        return await self._async_connection_step(
            "reauth_confirm", user_input, self._get_reauth_entry()
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set a new endpoint or token for the paired bridge."""
        if user_input and CONF_ENDPOINT in user_input:
            return await self._async_connection_step(
                "https", user_input, self._get_reconfigure_entry()
            )
        return self.async_show_menu(
            step_id="reconfigure", menu_options=[TRANSPORT_HTTPS, TRANSPORT_MQTT]
        )

    def _reconfigure_entry(self) -> ConfigEntry | None:
        if self.source == SOURCE_RECONFIGURE:
            return self._get_reconfigure_entry()
        return None

    async def _async_finish_pairing(
        self,
        device_id: str,
        data: dict[str, Any],
        entry: ConfigEntry | None,
        *,
        name: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(device_id)
        if entry is not None:
            self._abort_if_unique_id_mismatch(reason="wrong_device")
            return self.async_update_reload_and_abort(
                entry, data=data, options=entry.options if options is None else options
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=name or NAME, data=data, options=options)

    async def _async_connection_step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
        entry: ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        fixed_endpoint = self._discovered_endpoint
        if step_id == "reauth_confirm" and entry is not None:
            fixed_endpoint = entry.data[CONF_ENDPOINT]
        if user_input is not None:
            raw_endpoint = fixed_endpoint or user_input.get(CONF_ENDPOINT, "")
            try:
                endpoint = normalize_endpoint(raw_endpoint)
            except ValueError:
                errors["base" if fixed_endpoint else CONF_ENDPOINT] = "invalid_endpoint"
            token = user_input.get(CONF_TOKEN, "")
            if not valid_token(token):
                errors[CONF_TOKEN] = "invalid_token"
            elif self._discovered_endpoint and not self._discovery_matches_token(token):
                errors["base"] = "discovery_token_mismatch"
            if not errors:
                client = KaraBoothClient(
                    async_get_clientsession(self.hass), endpoint, token
                )
                try:
                    status = await client.async_get_status()
                except KaraBoothAuthError:
                    errors["base"] = "invalid_auth"
                except KaraBoothProtocolError:
                    errors["base"] = "invalid_response"
                except KaraBoothError:
                    errors["base"] = "cannot_connect"
                else:
                    if self._discovered_endpoint and status.device_id != self.unique_id:
                        errors["base"] = "discovery_wrong_device"
                    else:
                        return await self._async_finish_pairing(
                            status.device_id,
                            {CONF_ENDPOINT: endpoint, CONF_TOKEN: token},
                            entry,
                            name=status.device_name,
                        )

        fields: dict[vol.Required, TextSelector] = {}
        if fixed_endpoint is None:
            fields[
                vol.Required(
                    CONF_ENDPOINT,
                    description={
                        "suggested_value": (
                            user_input.get(CONF_ENDPOINT)
                            if user_input is not None
                            else entry.data.get(CONF_ENDPOINT, "")
                            if entry is not None
                            else ""
                        )
                    },
                )
            ] = TextSelector()
        fields[vol.Required(CONF_TOKEN)] = TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders=(
                {"endpoint": self._discovered_endpoint}
                if self._discovered_endpoint
                else None
            ),
        )

    def _discovery_matches_token(self, token: str) -> bool:
        """Bind the advertised origin to the token before sending credentials."""
        if self._discovery_proof is None:
            return False
        message = f"karabooth/https-discovery/v1\n{self.unique_id}\n{self._discovered_endpoint}"
        actual = hmac.digest(token.encode(), message.encode(), "sha256").hex()
        return hmac.compare_digest(self._discovery_proof, actual)

    async def async_step_mqtt(
        self, user_input: MqttServiceInfo | dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair with a bridge on Home Assistant's configured MQTT broker."""
        if self.source == SOURCE_MQTT:
            if not isinstance(user_input, MqttServiceInfo):
                return self.async_abort(reason="invalid_discovery_info")
            return await self._async_mqtt_discovery(user_input)
        if isinstance(user_input, MqttServiceInfo):
            return self.async_abort(reason="invalid_discovery_info")
        if not self.hass.config_entries.async_entries("mqtt"):
            return await self.async_step_mqtt_setup(user_input)

        errors: dict[str, str] = {}
        entry = self._reconfigure_entry()
        saved_key = entry.options.get(CONF_CONTROL_KEY) if entry is not None else None
        if user_input is not None:
            device_id = user_input.get(CONF_DEVICE_ID, "")
            if not valid_bridge_id(device_id):
                errors[CONF_DEVICE_ID] = "invalid_device_id"
            endpoint = user_input.get(CONF_ENDPOINT, "")
            token = user_input.get(CONF_TOKEN, "")
            new_key = user_input.get(CONF_CONTROL_KEY, "")
            if new_key and not valid_control_key(new_key):
                errors[CONF_CONTROL_KEY] = "invalid_control_key"
            if endpoint or token:
                try:
                    endpoint = normalize_endpoint(endpoint)
                except ValueError:
                    errors[CONF_ENDPOINT] = "invalid_endpoint"
                if not valid_token(token):
                    errors[CONF_TOKEN] = "invalid_token"
            if not errors:
                status, error = await self._async_mqtt_status(device_id, endpoint, token)
                if error:
                    errors["base"] = error
                else:
                    data = {CONF_TRANSPORT: TRANSPORT_MQTT}
                    if endpoint:
                        data.update({CONF_ENDPOINT: endpoint, CONF_TOKEN: token})
                    options = dict(entry.options) if entry is not None else {}
                    _update_control_key(options, user_input)
                    return await self._async_finish_pairing(
                        device_id,
                        data,
                        entry,
                        name=status.device_name if status else None,
                        options=options,
                    )

        previous = user_input or (entry.data if entry is not None else {})
        fields = {
            vol.Required(
                CONF_DEVICE_ID,
                description={
                    "suggested_value": previous.get(
                        CONF_DEVICE_ID, entry.unique_id if entry is not None else ""
                    )
                },
            ): TextSelector(),
            vol.Optional(
                CONF_ENDPOINT,
                description={"suggested_value": previous.get(CONF_ENDPOINT, "")},
            ): TextSelector(),
            vol.Optional(CONF_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            **_control_key_fields(saved_key),
        }
        return self.async_show_form(
            step_id="mqtt", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_mqtt_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Guide the user through the separate built-in MQTT setup flow."""
        if user_input and user_input.get("use_https"):
            return await self.async_step_https()
        if self.hass.config_entries.async_entries("mqtt"):
            return await self.async_step_mqtt()
        return self.async_show_form(
            step_id="mqtt_setup",
            data_schema=vol.Schema(
                {vol.Optional("use_https", default=False): BooleanSelector()}
            ),
            errors={"base": "mqtt_not_configured"} if user_input is not None else {},
            description_placeholders={"mqtt_setup_url": _MQTT_SETUP_URL},
        )

    async def _async_mqtt_discovery(
        self, discovery_info: MqttServiceInfo
    ) -> ConfigFlowResult:
        """Use availability to find a bridge, then look for its optional name."""
        parts = discovery_info.topic.split("/")
        if (
            len(parts) != 4
            or parts[:2] != ["karabooth", "v1"]
            or parts[3] != "availability"
            or not valid_bridge_id(device_id := parts[2])
            or discovery_info.payload not in ("online", b"online")
        ):
            return self.async_abort(reason="invalid_discovery_info")

        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured()
        name = None
        try:
            async with asyncio.timeout(_MQTT_DISCOVERY_STATUS_TIMEOUT):
                status = await self._async_read_mqtt_status(device_id)
                name = status.device_name
                self._mqtt_discovery_requires_key = status.control_key_required
        except (KaraBoothError, TimeoutError):
            pass
        self.context["title_placeholders"] = {"name": name or f"{NAME} ({device_id[:8]})"}
        return await self.async_step_mqtt_discovery_confirm()

    async def async_step_mqtt_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify fresh MQTT state when the administrator confirms discovery."""
        device_id = self.unique_id
        if device_id is None:
            return self.async_abort(reason="invalid_discovery_info")
        errors = {}
        if user_input is not None:
            key = user_input.get(CONF_CONTROL_KEY, "")
            if key and not valid_control_key(key):
                errors[CONF_CONTROL_KEY] = "invalid_control_key"
            else:
                status, error = await self._async_mqtt_status(device_id, "", "")
                if error:
                    errors["base"] = error
                else:
                    return await self._async_finish_pairing(
                        device_id,
                        {CONF_TRANSPORT: TRANSPORT_MQTT},
                        None,
                        name=status.device_name if status else None,
                        options={CONF_CONTROL_KEY: key} if key else None,
                    )
        fields = None
        if self._mqtt_discovery_requires_key:
            fields = vol.Schema(_control_key_fields())
        return self.async_show_form(
            step_id="mqtt_discovery_confirm",
            errors=errors,
            data_schema=fields,
            description_placeholders={"name": self.context["title_placeholders"]["name"]},
        )

    async def _async_mqtt_status(
        self, device_id: str, endpoint: str, token: str
    ) -> tuple[KaraBoothStatus | None, str | None]:
        """Validate the selected bridge and translate its connection failures."""
        from .mqtt_transport import KaraBoothMqttNotConfigured

        if not self.hass.config_entries.async_entries("mqtt"):
            return None, "mqtt_not_configured"
        try:
            return await self._async_validate_mqtt(device_id, endpoint, token), None
        except KaraBoothAuthError:
            return None, "invalid_auth"
        except KaraBoothProtocolError:
            return None, "camera_wrong_device"
        except KaraBoothMqttNotConfigured:
            return None, "mqtt_not_configured"
        except KaraBoothError:
            return None, "mqtt_cannot_connect"

    async def _async_validate_mqtt(
        self, device_id: str, endpoint: str, token: str
    ) -> KaraBoothStatus:
        status = await self._async_read_mqtt_status(device_id)
        if endpoint:
            camera = KaraBoothClient(
                async_get_clientsession(self.hass), endpoint, token
            )
            if (await camera.async_get_status()).device_id != device_id:
                raise KaraBoothProtocolError(
                    "Camera endpoint has a different bridge identity"
                )
        return status

    async def _async_read_mqtt_status(self, device_id: str) -> KaraBoothStatus:
        from .mqtt_transport import KaraBoothMqttClient

        mqtt_client = KaraBoothMqttClient(self.hass, device_id)
        try:
            return await mqtt_client.async_pair()
        finally:
            mqtt_client.async_close()


class KaraBoothOptionsFlow(OptionsFlowWithReload):
    """Configure playback metadata and the optional MQTT control key."""

    automatic_reload = False

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store options and reload MQTT only when its control key changes."""
        options = dict(self.config_entry.options)
        saved_key = options.get(CONF_CONTROL_KEY)
        is_mqtt = self.config_entry.data.get(CONF_TRANSPORT) == TRANSPORT_MQTT
        fields: dict[vol.Marker, TextSelector | BooleanSelector] = {
            vol.Required(
                CONF_SHOW_MEDIA_DETAILS,
                default=bool(options.get(CONF_SHOW_MEDIA_DETAILS)),
            ): BooleanSelector(),
        }
        if is_mqtt:
            fields.update(_control_key_fields(saved_key))
        errors = {}
        if user_input is not None:
            key = user_input.get(CONF_CONTROL_KEY)
            if is_mqtt and key and not valid_control_key(key):
                errors[CONF_CONTROL_KEY] = "invalid_control_key"
            else:
                options[CONF_SHOW_MEDIA_DETAILS] = user_input[CONF_SHOW_MEDIA_DETAILS]
                if is_mqtt:
                    _update_control_key(options, user_input)
                    self.automatic_reload = saved_key != options.get(CONF_CONTROL_KEY)
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields), errors=errors
        )
