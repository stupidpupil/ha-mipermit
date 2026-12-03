"""Shared fixtures for MiPermit tests."""

from __future__ import annotations

import pytest

from custom_components.mipermit import browser

# pytest-homeassistant's hass fixture loads custom_components/ by default.


@pytest.fixture(autouse=True)
def reset_activation_locks():
    """Give each test fresh per-account locks (each test has its own loop)."""
    browser._ACTIVATION_LOCKS.clear()
    yield
    browser._ACTIVATION_LOCKS.clear()
