"""MiPermit integration for Home Assistant."""
from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse

from .const import (
    DOMAIN,
    SERVICE_GET_PERMITS,
    SERVICE_ACTIVATE_PERMIT,
    CONF_CDP_URL,
    CONF_USERNAME,
)
from .browser import MiPermitBrowser, normalise_registration
from .config_flow import account_unique_id

_LOGGER = logging.getLogger(__name__)

GET_PERMITS_SCHEMA = vol.Schema(
    {
        vol.Required("operator"): str,
    }
)

ACTIVATE_PERMIT_SCHEMA = vol.Schema(
    {
        vol.Required("operator"): str,
        vol.Required("registration"): vol.All(
            str, normalise_registration, vol.Length(min=1)
        ),
        vol.Required("permit_type"): str,
        vol.Required("duration"): vol.All(int, vol.Range(min=1, max=100)),
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up MiPermit from a config entry."""

    # Entries created before unique IDs were normalised used the username
    # exactly as typed. Bring them in line so duplicates are detected,
    # unless another entry already holds the normalised ID.
    unique_id = account_unique_id(entry.data[CONF_USERNAME])
    if (
        entry.unique_id != unique_id
        and hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
        is None
    ):
        hass.config_entries.async_update_entry(entry, unique_id=unique_id)

    async def handle_get_permits(call: ServiceCall) -> dict:
        """Handle the get_permits service call."""
        browser = MiPermitBrowser(
            hass,
            entry.data["username"],
            entry.data["password"],
            entry.data[CONF_CDP_URL],
        )
        return await browser.get_active_permits(call.data["operator"])

    async def handle_activate_permit(call: ServiceCall) -> dict:
        """Handle the activate_permit service call."""
        browser = MiPermitBrowser(
            hass,
            entry.data["username"],
            entry.data["password"],
            entry.data[CONF_CDP_URL],
        )
        return await browser.activate_permit(
            call.data["operator"],
            call.data["registration"],
            call.data["permit_type"],
            call.data["duration"],
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_PERMITS,
        handle_get_permits,
        schema=GET_PERMITS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_ACTIVATE_PERMIT,
        handle_activate_permit,
        schema=ACTIVATE_PERMIT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    hass.services.async_remove(DOMAIN, SERVICE_GET_PERMITS)
    hass.services.async_remove(DOMAIN, SERVICE_ACTIVATE_PERMIT)
    return True
