"""Run the real in-page JavaScript in Node against a fake MiPermit page.

The page steps in MiPermitBrowser are driven through NodeCDP, which builds
the call exactly as CDPSession.evaluate does and runs it in Node with a
minimal fake DOM. Skipped when Node isn't installed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from typing import Any

from homeassistant.core import HomeAssistant
import pytest

from custom_components.mipermit import browser
from custom_components.mipermit.exceptions import (
    InvalidCredentials,
    MiPermitError,
    SiteTimeout,
)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")

# A fake document covering just the selectors MiPermitBrowser uses.
FAKE_DOM = r"""
const PAGE = JSON.parse(process.argv[1]);
const el = (props) => Object.assign(
  {click() {}, dispatchEvent() {}, querySelector: () => null}, props);
const select = (values) => ({
  options: values.map(v => ({text: v, value: v})),
  _v: "",
  get value() { return this._v; },
  // Like a real <select>: unknown values leave nothing selected
  set value(v) { this._v = this.options.some(o => o.value === v) ? v : ""; },
  dispatchEvent() {},
});
const permitTypes = PAGE.permitTypes ? select(PAGE.permitTypes) : null;
const durations = PAGE.durations ? select(PAGE.durations) : null;
const buttons = PAGE.buttons || [];
globalThis.Event = class {};
globalThis.location = {href: PAGE.href || "about:blank"};
globalThis.document = {
  querySelector(sel) {
    if (sel === "#VisitorPermitType") return permitTypes;
    if (sel === "#VisitorSpanLength") return durations;
    if (sel.includes("validateVisitorPermit")) {
      return buttons.some(b => (b.onclick || "").includes("validateVisitorPermit"))
        ? el({}) : null;
    }
    // All fake buttons are <button type="button">, as on MiPermit's page
    if (sel.includes("button[type='button']")) {
      return buttons.length ? el({}) : null;
    }
    return null;
  },
  querySelectorAll(sel) {
    if (sel.startsWith("form")) {
      return (PAGE.forms || []).map(text => el({innerText: text, querySelector: () => el({})}));
    }
    if (sel.includes("alert-danger")) {
      return (PAGE.alerts || []).map(a => el({
        innerText: a.text,
        offsetParent: a.visible === false ? null : {},
        querySelector: () => (a.strong ? {innerText: a.strong} : null),
      }));
    }
    if (sel.includes("button")) {
      return buttons.map(b => el({innerText: b.text || "", value: b.value || ""}));
    }
    return [];
  },
};
Promise.resolve(eval(process.argv[2])).then(
  v => console.log(JSON.stringify(v === undefined ? null : v)));
"""


class NodeCDP:
    """CDPSession stand-in: evaluate() runs in Node; navigation is a no-op."""

    def __init__(self, page: dict[str, Any]) -> None:
        self.page = page
        self.calls: list[tuple[Any, Any]] = []

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        # Same wrapping as CDPSession.evaluate
        if arg is not None:
            call_expr = f"({expression})({json.dumps(arg)})"
        else:
            call_expr = f"({expression})()"
        proc = await asyncio.create_subprocess_exec(
            "node",
            "-e",
            FAKE_DOM,
            json.dumps(self.page),
            call_expr,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode:
            raise MiPermitError(f"JavaScript error in page: {err.decode()}")
        result = json.loads(out)
        self.calls.append((arg, result))
        return result

    def clear_events(self) -> None:
        pass

    async def navigate(self, *_: Any, **__: Any) -> None:
        pass

    async def wait_for_element(self, *_: Any, **__: Any) -> None:
        pass

    async def wait_for_load(self, *_: Any, **__: Any) -> None:
        pass

    async def wait_for_url_contains(self, *_: Any, **__: Any) -> None:
        pass

    async def fill(self, *_: Any) -> None:
        pass

    async def click(self, *_: Any) -> None:
        pass


@pytest.fixture
def mipermit(hass: HomeAssistant) -> browser.MiPermitBrowser:
    return browser.MiPermitBrowser(hass, "user", "pw", "ws://unused")


# --- Operator selection -----------------------------------------------------

OPERATORS = {
    "forms": [
        "Cardiff City Council\nSelect",
        "Cardiff Bay Parking Ltd\nSelect",
        "Vale of Glamorgan Council\nSelect",
    ]
}


@pytest.mark.parametrize(
    ("operator", "form_index"),
    [
        ("Cardiff City Council", 0),
        ("  cardiff   CITY council ", 0),  # case and spacing ignored
        ("Vale of Glamorgan", 2),  # unambiguous part of a name
    ],
)
async def test_operator_selected(mipermit, operator: str, form_index: int) -> None:
    cdp = NodeCDP(OPERATORS)
    await mipermit._navigate_to_operator(cdp, operator)
    submitted, _ = cdp.calls[-1]
    assert submitted["index"] == form_index


async def test_operator_ambiguous(mipermit) -> None:
    with pytest.raises(
        MiPermitError, match="'Cardiff' is ambiguous.*Cardiff City.*Cardiff Bay"
    ):
        await mipermit._navigate_to_operator(NodeCDP(OPERATORS), "Cardiff")


async def test_operator_not_found_lists_available(mipermit) -> None:
    with pytest.raises(
        MiPermitError, match="not found.*available: .*Vale of Glamorgan"
    ):
        await mipermit._navigate_to_operator(NodeCDP(OPERATORS), "Swansea Council")


# --- Permit form ------------------------------------------------------------

FORM = {
    "permitTypes": ["Visitor - Red (850 x 1 hour)", "Visitor - Blue (10 x 1 day)"],
    "durations": ["1", "2", "3", "4"],
    "buttons": [
        {"text": "Menu"},  # e.g. a navbar toggle, earlier in the page
        {"text": "Continue", "onclick": "validateVisitorPermit(event);"},
    ],
}


@pytest.mark.parametrize(
    ("pattern", "option"),
    [
        ("Red", "Visitor - Red (850 x 1 hour)"),
        ("(?<colour>Blue)", "Visitor - Blue (10 x 1 day)"),  # JS-only syntax
    ],
)
async def test_permit_form_filled(
    mipermit, caplog: pytest.LogCaptureFixture, pattern: str, option: str
) -> None:
    caplog.set_level(logging.DEBUG, logger=browser.__name__)
    await mipermit._fill_permit_form(NodeCDP(FORM), "BD51SMR", pattern, 2)
    assert f"Matched permit type option: {option}" in caplog.text


async def test_permit_type_python_only_regex_rejected(mipermit) -> None:
    with pytest.raises(
        MiPermitError, match="Invalid permit_type regex '\\(\\?P<c>Blue\\)'"
    ):
        await mipermit._fill_permit_form(NodeCDP(FORM), "BD51SMR", "(?P<c>Blue)", 1)


async def test_permit_type_no_match_lists_available(mipermit) -> None:
    with pytest.raises(
        MiPermitError, match="No permit type matching 'Green'.*Visitor - Red"
    ):
        await mipermit._fill_permit_form(NodeCDP(FORM), "BD51SMR", "Green", 1)


async def test_unavailable_duration_rejected(mipermit) -> None:
    with pytest.raises(MiPermitError, match="Duration '9' hours not available"):
        await mipermit._fill_permit_form(NodeCDP(FORM), "BD51SMR", "Red", 9)


async def test_continue_found_by_label_when_handler_renamed(mipermit) -> None:
    page = {**FORM, "buttons": [{"text": "Menu"}, {"text": " Continue "}]}
    await mipermit._fill_permit_form(NodeCDP(page), "BD51SMR", "Red", 1)


async def test_other_buttons_never_clicked_as_continue(mipermit) -> None:
    """Regression: any type=button button used to be clicked as Continue."""
    page = {**FORM, "buttons": [{"text": "Menu"}, {"text": "Close"}]}
    with pytest.raises(MiPermitError, match="Could not find the Continue button"):
        await mipermit._fill_permit_form(NodeCDP(page), "BD51SMR", "Red", 1)


# --- Login ------------------------------------------------------------------

LOGIN = "https://secure.mipermit.com/root/Application/Login.aspx"


async def test_login_succeeds_on_account_page(mipermit) -> None:
    page = {"href": "https://secure.mipermit.com/root/Account/AccountManagement.aspx"}
    await mipermit._do_login(NodeCDP(page))


async def test_login_rejected_quotes_mipermit_headline(mipermit) -> None:
    page = {
        "href": LOGIN,
        "alerts": [
            {
                # As MiPermit renders it: headline in <strong>, then advice
                "strong": "Your login details are incorrect.",
                "text": "Your login details are incorrect.\n\nIf you have forgotten "
                "your password, you can reset your password here.",
            }
        ],
    }
    with pytest.raises(
        InvalidCredentials,
        match=r"^MiPermit rejected the login: Your login details are incorrect\.$",
    ):
        await mipermit._do_login(NodeCDP(page))


@pytest.mark.parametrize(
    "alerts",
    [
        [],
        [{"text": "Invalid PIN", "visible": False}],  # hidden alerts ignored
        [{"text": "   "}],  # empty alerts ignored
    ],
)
async def test_login_without_error_times_out_as_site_timeout(
    mipermit, monkeypatch: pytest.MonkeyPatch, alerts: list
) -> None:
    monkeypatch.setattr(browser, "NAV_TIMEOUT", 0.2)
    with pytest.raises(SiteTimeout, match="didn't finish logging in"):
        await mipermit._do_login(NodeCDP({"href": LOGIN, "alerts": alerts}))
