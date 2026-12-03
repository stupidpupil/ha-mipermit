"""Tests for activate_permit / get_active_permits error handling.

The browser steps themselves are replaced with stubs here; see
test_cdp_session.py for the CDP layer and test_page_scripts.py for the
in-page JavaScript.
"""

from __future__ import annotations

import asyncio
from typing import Any, Self

from homeassistant.core import HomeAssistant
import pytest

from custom_components.mipermit import browser
from custom_components.mipermit.exceptions import MiPermitError


class FakeCDP:
    """Stands in for CDPSession; only what _confirm_modal touches."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        pass

    def clear_events(self) -> None:
        pass

    async def wait_for_element(self, *_: Any, **__: Any) -> None:
        pass

    async def click(self, *_: Any) -> None:
        pass

    async def wait_for_load(self, **_: Any) -> None:
        pass

    async def wait_for_permits_or_empty(self, **_: Any) -> bool:
        return False


PERMIT = {"registration": "BD51 SMR", "status": "Active"}


def make_browser(hass: HomeAssistant, **steps: Any) -> browser.MiPermitBrowser:
    """Return a MiPermitBrowser whose page steps succeed unless overridden."""
    br = browser.MiPermitBrowser(hass, "user", "pw", "ws://unused")
    br._cdp_session = FakeCDP  # type: ignore[method-assign]

    async def ok(*_: Any) -> None:
        return None

    async def permits(*_: Any) -> list[dict]:
        return [PERMIT]

    br._do_login = ok
    br._navigate_to_operator = ok
    br._fill_permit_form = ok
    br._scrape_active_permits = permits
    for name, step in steps.items():
        setattr(br, name, step)
    return br


async def fail(*_: Any) -> None:
    raise MiPermitError("bad thing")


async def hang(*_: Any) -> None:
    await asyncio.sleep(10)


async def test_success_finds_permit_ignoring_spaces(hass: HomeAssistant) -> None:
    result = await make_browser(hass).activate_permit("Op", "bd51smr", "Red", 1)
    assert result == {"success": True, "permit": PERMIT, "all_active_permits": [PERMIT]}


async def test_failure_before_confirm_is_plain_error(hass: HomeAssistant) -> None:
    br = make_browser(hass, _fill_permit_form=fail)
    result = await br.activate_permit("Op", "BD51SMR", "Red", 1)
    assert result == {"success": False, "error": "bad thing"}


async def test_failure_after_confirm_is_outcome_unknown(hass: HomeAssistant) -> None:
    br = make_browser(hass, _scrape_active_permits=fail)
    result = await br.activate_permit("Op", "BD51SMR", "Red", 1)
    assert result["success"] is False
    assert result["outcome_unknown"] is True
    assert "check MiPermit before retrying" in result["error"]
    assert "bad thing" in result["error"]


async def test_timeout_before_confirm(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "SERVICE_TIMEOUT", 0.1)
    result = await make_browser(hass, _do_login=hang).activate_permit(
        "Op", "BD51SMR", "Red", 1
    )
    assert result == {"success": False, "error": "Timed out after 0.1 seconds"}


async def test_timeout_after_confirm_is_outcome_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "SERVICE_TIMEOUT", 0.1)
    br = make_browser(hass, _scrape_active_permits=hang)
    result = await br.activate_permit("Op", "BD51SMR", "Red", 1)
    assert result["outcome_unknown"] is True
    assert "Timed out after 0.1 seconds" in result["error"]


async def test_get_permits_timeout(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "SERVICE_TIMEOUT", 0.1)
    result = await make_browser(hass, _do_login=hang).get_active_permits("Op")
    assert result == {"success": False, "error": "Timed out after 0.1 seconds"}


async def test_activations_for_one_account_do_not_overlap(
    hass: HomeAssistant,
) -> None:
    log: list[str] = []

    async def tracked_login(*_: Any) -> None:
        log.append("start")
        await asyncio.sleep(0.05)
        log.append("end")

    await asyncio.gather(
        make_browser(hass, _do_login=tracked_login).activate_permit(
            "Op", "A1", "Red", 1
        ),
        make_browser(hass, _do_login=tracked_login).activate_permit(
            "Op", "B2", "Red", 1
        ),
    )
    assert log == ["start", "end", "start", "end"]
