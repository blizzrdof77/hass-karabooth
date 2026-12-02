"""Set up or reconnect a KaraBooth bridge from the Home Assistant UI."""

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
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
    valid_token,
)
from .const import CONF_ENDPOINT, CONF_TOKEN, DOMAIN, NAME


class KaraBoothConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair and maintain a config entry for one bridge device."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect to a new bridge."""
        return await self._async_connection_step("user", user_input)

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
        return await self._async_connection_step(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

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
                    await self.async_set_unique_id(status.device_id)
                    data = {CONF_ENDPOINT: endpoint, CONF_TOKEN: token}
                    if entry is not None:
                        self._abort_if_unique_id_mismatch(reason="wrong_device")
                        return self.async_update_reload_and_abort(
                            entry, data_updates=data
                        )
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(title=NAME, data=data)

        fields: dict[vol.Required, TextSelector] = {}
        if step_id != "reauth_confirm":
            fields[
                vol.Required(
                    CONF_ENDPOINT,
                    description={
                        "suggested_value": (
                            user_input.get(CONF_ENDPOINT)
                            if user_input is not None
                            else entry.data[CONF_ENDPOINT]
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
