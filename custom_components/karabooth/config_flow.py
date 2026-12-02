"""Set up or reconnect a KaraBooth bridge from the Home Assistant UI."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    KaraBoothAuthError,
    KaraBoothClient,
    KaraBoothError,
    KaraBoothProtocolError,
    normalize_endpoint,
    valid_bridge_id,
    valid_token,
)
from .const import (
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


class KaraBoothConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair and maintain a config entry for one bridge device."""

    VERSION = 1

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
        self, device_id: str, data: dict[str, Any], entry: ConfigEntry | None
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(device_id)
        if entry is not None:
            self._abort_if_unique_id_mismatch(reason="wrong_device")
            return self.async_update_reload_and_abort(entry, data=data)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=NAME, data=data)

    async def _async_connection_step(
        self,
        step_id: str,
        user_input: dict[str, Any] | None,
        entry: ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            raw_endpoint = (
                entry.data[CONF_ENDPOINT]
                if step_id == "reauth_confirm" and entry is not None
                else user_input.get(CONF_ENDPOINT, "")
            )
            try:
                endpoint = normalize_endpoint(raw_endpoint)
            except ValueError:
                errors[CONF_ENDPOINT if step_id != "reauth_confirm" else "base"] = (
                    "invalid_endpoint"
                )
            token = user_input.get(CONF_TOKEN, "")
            if not valid_token(token):
                errors[CONF_TOKEN] = "invalid_token"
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
                    return await self._async_finish_pairing(
                        status.device_id,
                        {CONF_ENDPOINT: endpoint, CONF_TOKEN: token},
                        entry,
                    )

        fields: dict[vol.Required, TextSelector] = {}
        if step_id != "reauth_confirm":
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
            step_id=step_id, data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair with a bridge on Home Assistant's configured MQTT broker."""
        errors: dict[str, str] = {}
        entry = self._reconfigure_entry()
        if user_input is not None:
            device_id = user_input.get(CONF_DEVICE_ID, "")
            if not valid_bridge_id(device_id):
                errors[CONF_DEVICE_ID] = "invalid_device_id"
            endpoint = user_input.get(CONF_ENDPOINT, "")
            token = user_input.get(CONF_TOKEN, "")
            if endpoint or token:
                try:
                    endpoint = normalize_endpoint(endpoint)
                except ValueError:
                    errors[CONF_ENDPOINT] = "invalid_endpoint"
                if not valid_token(token):
                    errors[CONF_TOKEN] = "invalid_token"
            if not errors:
                if not self.hass.config_entries.async_entries("mqtt"):
                    errors["base"] = "mqtt_not_configured"
                else:
                    try:
                        await self._async_validate_mqtt(device_id, endpoint, token)
                    except KaraBoothAuthError:
                        errors["base"] = "invalid_auth"
                    except KaraBoothProtocolError:
                        errors["base"] = "camera_wrong_device"
                    except KaraBoothError as err:
                        from .mqtt_transport import KaraBoothMqttNotConfigured

                        errors["base"] = (
                            "mqtt_not_configured"
                            if isinstance(err, KaraBoothMqttNotConfigured)
                            else "mqtt_cannot_connect"
                        )
                    else:
                        data = {CONF_TRANSPORT: TRANSPORT_MQTT}
                        if endpoint:
                            data.update({CONF_ENDPOINT: endpoint, CONF_TOKEN: token})
                        return await self._async_finish_pairing(device_id, data, entry)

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
        }
        return self.async_show_form(
            step_id="mqtt", data_schema=vol.Schema(fields), errors=errors
        )

    async def _async_validate_mqtt(
        self, device_id: str, endpoint: str, token: str
    ) -> None:
        from .mqtt_transport import KaraBoothMqttClient

        mqtt_client = KaraBoothMqttClient(self.hass, device_id)
        try:
            await mqtt_client.async_pair()
        finally:
            mqtt_client.async_close()
        if endpoint:
            camera = KaraBoothClient(
                async_get_clientsession(self.hass), endpoint, token
            )
            if (await camera.async_get_status()).device_id != device_id:
                raise KaraBoothProtocolError(
                    "Camera endpoint has a different bridge identity"
                )


class KaraBoothOptionsFlow(OptionsFlow):
    """Configure optional playback metadata in Home Assistant."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store the opt-in and preserve the HA room and QR choices."""
        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SHOW_MEDIA_DETAILS,
                        default=bool(
                            self.config_entry.options.get(CONF_SHOW_MEDIA_DETAILS)
                        ),
                    ): BooleanSelector()
                }
            ),
        )
