"""Config flow and config entry unique ID tests."""

from __future__ import annotations

import logging
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.mipermit.const import DOMAIN
from custom_components.mipermit.exceptions import (
    CannotConnect,
    InvalidCredentials,
    SiteTimeout,
)

VALIDATE = "custom_components.mipermit.config_flow.MiPermitBrowser.validate_login"
CDP = "ws://homeassistant:3000"


def _entry(unique_id: str, username: str) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        version=2,
        data={"username": username, "password": "x", "cdp_url": CDP},
    )


async def _start_flow(hass: HomeAssistant, username: str = "me@example.com"):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": username, "password": "pw"}
    )


async def test_new_account_created_with_normalised_id(hass: HomeAssistant) -> None:
    """Unique ID is trimmed and lowercased; stored username keeps its case."""
    with patch(VALIDATE) as validate:
        result = await _start_flow(hass, "  Me@Example.com ")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "cdp"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cdp_url": CDP}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == "me@example.com"
    assert entry.data == {
        "username": "Me@Example.com",
        "password": "pw",
        "cdp_url": CDP,
    }
    assert entry.title == "MiPermit (Me@Example.com)"
    validate.assert_awaited_once()


async def test_duplicate_aborts_before_browser_login(hass: HomeAssistant) -> None:
    """An existing account in a different case is rejected in step 1."""
    _entry("me@example.com", "me@example.com").add_to_hass(hass)
    with patch(VALIDATE) as validate:
        result = await _start_flow(hass, " ME@example.COM")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    validate.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (InvalidCredentials("bad"), "invalid_auth"),
        (CannotConnect("no browser"), "cannot_connect"),
        (SiteTimeout("slow"), "timeout"),
        (TimeoutError(), "timeout"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_validation_errors_shown_and_recoverable(
    hass: HomeAssistant, error: Exception, expected: str
) -> None:
    """Each failure maps to its form error, and the user can then retry."""
    with patch(VALIDATE, side_effect=error):
        result = await _start_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cdp_url": CDP}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "cdp"
    assert result["errors"] == {"base": expected}

    with patch(VALIDATE):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cdp_url": CDP}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_legacy_unique_id_normalised_on_setup(hass: HomeAssistant) -> None:
    """Entries created with an un-normalised unique ID are updated on setup."""
    entry = _entry("Me@Example.com", "Me@Example.com")
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert entry.unique_id == "me@example.com"
    assert hass.services.has_service(DOMAIN, "get_permits")
    assert hass.services.has_service(DOMAIN, "activate_permit")


async def test_legacy_update_skipped_if_id_taken(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Don't give two entries the same unique ID."""
    _entry("me@example.com", "me@example.com").add_to_hass(hass)
    legacy = _entry("Me@Example.com", "Me@Example.com")
    legacy.add_to_hass(hass)
    caplog.set_level(logging.WARNING)

    assert await hass.config_entries.async_setup(legacy.entry_id)
    await hass.async_block_till_done()

    assert legacy.state is config_entries.ConfigEntryState.LOADED
    assert legacy.unique_id == "Me@Example.com"
    assert "already in use" not in caplog.text


async def test_unload_removes_services(hass: HomeAssistant) -> None:
    """Unloading the entry removes its services."""
    entry = _entry("me@example.com", "me@example.com")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is config_entries.ConfigEntryState.NOT_LOADED
    assert not hass.services.has_service(DOMAIN, "get_permits")
