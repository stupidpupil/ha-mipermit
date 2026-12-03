r"""CDP-based browser automation for MiPermit.

Communicates with a remote Browserless Chrome instance using the Chrome
DevTools Protocol (CDP) directly over WebSockets (via aiohttp, which Home
Assistant already ships), with no dependency on
Playwright or any other browser automation library.

All public methods are async and run on the HA event loop. No executor
thread is needed.

JavaScript run in the page is written as raw string literals (with an r
prefix), so regexes and escapes such as /\d+/ or "\n" are written exactly as
they would be in a .js file. Keep the r prefix on any new snippet.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Self

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import URL_LOGIN
from .exceptions import CannotConnect, InvalidCredentials, MiPermitError, SiteTimeout

_LOGGER = logging.getLogger(__name__)

# Seconds (float) used for navigation and element waits
NAV_TIMEOUT = 30.0
ELEMENT_TIMEOUT = 15.0
POLL_INTERVAL = 0.25
# Upper bound on a whole service call (login, navigation, form, scrape)
SERVICE_TIMEOUT = 180.0
# Upper bound on opening the Browserless tab and connecting to it
CONNECT_TIMEOUT = 15.0
# Upper bound on each best-effort cleanup step (closing tabs and sockets)
CLOSE_TIMEOUT = 5.0

# One lock per MiPermit account, so activations never overlap
_ACTIVATION_LOCKS: dict[str, asyncio.Lock] = {}


def normalise_registration(registration: str) -> str:
    """Return a vehicle registration uppercased with all whitespace removed.

    "bd51 smr" and "BD51SMR" are the same vehicle; UK registrations carry no
    meaning in their spacing.
    """
    return "".join(registration.split()).upper()


def _describe(exc: BaseException) -> str:
    """Return a useful message even for exceptions with no text (e.g. timeouts)."""
    if isinstance(exc, TimeoutError) and not str(exc):
        return f"Timed out after {SERVICE_TIMEOUT:g} seconds"
    return str(exc) or type(exc).__name__


class MiPermitBrowser:
    """Drives MiPermit via raw CDP over WebSockets."""

    def __init__(
        self,
        hass: HomeAssistant,
        username: str,
        password: str,
        cdp_url: str,
    ) -> None:
        """Initialise with HA instance, credentials, and Browserless CDP URL."""
        self._hass = hass
        self._username = username
        self._password = password
        self._cdp_url = cdp_url
        # Set just before the confirm button is clicked in activate_permit
        self._confirm_clicked = False

    def _cdp_session(self) -> CDPSession:
        """Return a new CDP session using HA's shared aiohttp client."""
        return CDPSession(async_get_clientsession(self._hass), self._cdp_url)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def validate_login(self) -> None:
        """Attempt a login.

        Raises InvalidCredentials, CannotConnect (Browserless problems) or
        SiteTimeout / asyncio.TimeoutError (MiPermit too slow) on failure.
        """
        async with self._cdp_session() as cdp:
            await self._do_login(cdp)

    async def get_active_permits(self, operator: str) -> dict[str, Any]:
        """Return all active permits for the given operator."""
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                async with self._cdp_session() as cdp:
                    await self._do_login(cdp)
                    await self._navigate_to_operator(cdp, operator)
                    permits = await self._scrape_active_permits(cdp)
                    return {"success": True, "permits": permits}
        except MiPermitError as exc:
            return {"success": False, "error": str(exc)}
        except TimeoutError as exc:
            _LOGGER.warning("get_permits timed out: %s", _describe(exc))
            return {"success": False, "error": _describe(exc)}
        except Exception as exc:
            _LOGGER.exception("Unexpected error in get_active_permits")
            return {"success": False, "error": _describe(exc)}

    async def activate_permit(
        self,
        operator: str,
        registration: str,
        permit_type: str,
        duration: int,
    ) -> dict[str, Any]:
        """Activate a visitor permit and return the result.

        Activations for the same account are serialised, so two overlapping
        calls can't both get as far as confirming.

        If anything fails after the confirm button may have been clicked, the
        response has ``outcome_unknown: true``: the permit may well have been
        issued, so callers should check before retrying.
        """
        registration = normalise_registration(registration)
        lock = _ACTIVATION_LOCKS.setdefault(self._username, asyncio.Lock())
        async with lock:
            self._confirm_clicked = False
            try:
                async with asyncio.timeout(SERVICE_TIMEOUT):
                    return await self._activate_permit(
                        operator, registration, permit_type, duration
                    )
            except Exception as exc:
                if self._confirm_clicked:
                    _LOGGER.exception(
                        "Error after confirming permit for %s; outcome unknown",
                        registration,
                    )
                    return {
                        "success": False,
                        "outcome_unknown": True,
                        "error": (
                            "The permit was submitted but the result could not "
                            "be verified; check MiPermit before retrying. "
                            f"({_describe(exc)})"
                        ),
                    }
                if isinstance(exc, MiPermitError):
                    return {"success": False, "error": str(exc)}
                if isinstance(exc, asyncio.TimeoutError):
                    _LOGGER.warning("activate_permit timed out: %s", _describe(exc))
                    return {"success": False, "error": _describe(exc)}
                _LOGGER.exception("Unexpected error in activate_permit")
                return {"success": False, "error": _describe(exc)}

    async def _activate_permit(
        self,
        operator: str,
        registration: str,
        permit_type: str,
        duration: int,
    ) -> dict[str, Any]:
        """Do the work of activate_permit (without the error handling)."""
        async with self._cdp_session() as cdp:
            await self._do_login(cdp)
            await self._navigate_to_operator(cdp, operator)
            await self._fill_permit_form(cdp, registration, permit_type, duration)
            await self._confirm_modal(cdp)
            permits = await self._scrape_active_permits(cdp)
            new_permit = next(
                (
                    p
                    for p in permits
                    if normalise_registration(p["registration"]) == registration
                ),
                None,
            )
            return {
                "success": True,
                "permit": new_permit,
                "all_active_permits": permits,
            }

    # ------------------------------------------------------------------
    # Page interaction helpers
    # ------------------------------------------------------------------

    async def _do_login(self, cdp: CDPSession) -> None:
        """Log in to MiPermit.

        Raises InvalidCredentials only when MiPermit visibly rejects the login,
        and SiteTimeout when it simply doesn't respond in time, so that a slow
        site isn't reported as a wrong password.
        """
        try:
            await cdp.navigate(URL_LOGIN)
            await cdp.wait_for_element("#MemberNumber", timeout=ELEMENT_TIMEOUT)
        except TimeoutError as exc:
            raise SiteTimeout("The MiPermit login page didn't load in time") from exc

        await cdp.fill("#MemberNumber", self._username)
        await cdp.fill("#PIN", self._password)
        cdp.clear_events()
        await cdp.click("button[type='submit']")

        # Wait for either the account page or a visible error on the login
        # page, whichever comes first.
        deadline = asyncio.get_running_loop().time() + NAV_TIMEOUT
        while True:
            try:
                state = await cdp.evaluate(r"""
                    () => {
                        if (location.href.includes("AccountManagement")) {
                            return {ok: true};
                        }
                        const errors = Array.from(document.querySelectorAll(
                            ".alert-danger, .validation-summary-errors, " +
                            ".field-validation-error, .text-danger"
                        ))
                            .filter(el => el.offsetParent !== null)
                            // MiPermit's alert puts the headline in <strong>,
                            // followed by password-reset advice
                            .map(el => (
                                el.querySelector("strong") || el
                            ).innerText.trim())
                            .filter(text => text);
                        return errors.length ? {error: errors.join(" ")} : null;
                    }
                """)
            except CannotConnect:
                raise
            except MiPermitError:
                # Typically "execution context destroyed" mid-navigation
                state = None

            if state and state.get("ok"):
                _LOGGER.debug("MiPermit login successful")
                return
            if state and state.get("error"):
                raise InvalidCredentials(
                    f"MiPermit rejected the login: {state['error']}"
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise SiteTimeout(
                    f"MiPermit didn't finish logging in within "
                    f"{NAV_TIMEOUT:g} seconds. The site may be slow, or the "
                    "username or password may be wrong."
                )
            await asyncio.sleep(POLL_INTERVAL)

    async def _navigate_to_operator(self, cdp: CDPSession, operator: str) -> None:
        """Click 'Activate Visitor Permit', then submit the operator form."""
        await cdp.wait_for_element("li#activate a", timeout=ELEMENT_TIMEOUT)
        cdp.clear_events()
        await cdp.click("li#activate a")
        await cdp.wait_for_load(timeout=NAV_TIMEOUT)

        # Pick the operator form. Prefer a form with a line of text exactly
        # equal to the operator name (ignoring case and surrounding spaces);
        # otherwise accept a substring match only if it is unambiguous.
        match = await cdp.evaluate(
            r"""
            (operator) => {
                const norm = s => s.replace(/\s+/g, " ").trim().toLowerCase();
                const wanted = norm(operator);
                const forms = Array.from(document.querySelectorAll(
                    'form[action^="../Application/ModuleLander.aspx"]'
                ));
                const labels = forms.map(
                    f => f.innerText.replace(/\s+/g, " ").trim().slice(0, 80)
                );
                const exact = forms.flatMap((f, i) =>
                    f.innerText.split("\n").some(line => norm(line) === wanted)
                        ? [i] : []
                );
                const partial = forms.flatMap((f, i) =>
                    norm(f.innerText).includes(wanted) ? [i] : []
                );
                const hits = exact.length ? exact : partial;
                return {
                    index: hits.length === 1 ? hits[0] : -1,
                    matches: hits.map(i => labels[i]),
                    available: labels,
                };
            }
        """,
            arg=operator,
        )

        form_index = match["index"]
        if form_index == -1:
            if match["matches"]:
                raise MiPermitError(
                    f"Car Park Operator '{operator}' is ambiguous on MiPermit; "
                    f"it matches: {'; '.join(match['matches'])}"
                )
            available = "; ".join(match["available"]) or "none"
            raise MiPermitError(
                f"Car Park Operator '{operator}' not found on MiPermit "
                f"(available: {available})"
            )

        # Submit that form via JS — avoids needing to click through the DOM
        cdp.clear_events()
        await cdp.evaluate(
            r"""
            (index) => {
                const forms = Array.from(document.querySelectorAll(
                    'form[action^="../Application/ModuleLander.aspx"]'
                ));
                const btn = forms[index].querySelector(
                    'input[type="submit"], button[type="submit"]'
                );
                if (btn) btn.click();
                else forms[index].submit();
            }
        """,
            arg=form_index,
        )

        await cdp.wait_for_url_contains("VisitorsManagement", timeout=NAV_TIMEOUT)
        await cdp.wait_for_load(timeout=NAV_TIMEOUT)
        _LOGGER.debug("Navigated to VisitorsManagement for operator: %s", operator)

    async def _scrape_active_permits(self, cdp: CDPSession) -> list[dict[str, str]]:
        """Scrape the permits table and return active rows only.

        If there are no permits for the selected date range, MiPermit omits the
        table and shows an "There are no permits to show..." alert instead, so
        we wait for either and return an empty list in the latter case.
        """
        if not await cdp.wait_for_permits_or_empty(timeout=ELEMENT_TIMEOUT):
            _LOGGER.debug("No permits to show; returning empty list")
            return []

        rows: list[dict] = await cdp.evaluate(r"""
            () => {
                const results = [];

                const mpdtRegExp = /(?<day>\d{2})\/(?<month>\d{2})\/(?<year>\d{4}) (?<hour>\d{2}):(?<minute>\d{2}):(?<second>\d{2})/

                const zonedDateTimeFromMiPermitDateTime = function(mpdt){
                    const match = mpdtRegExp.exec(mpdt);

                    if (match == null) return null;

                    const info = {
                        ... match.groups,
                        timeZone: "Europe/London"
                    };

                    return Temporal.ZonedDateTime.from(info);
                }

                const haDateTimeFromMiPermitDateTime = function(mpdt){
                    const zdt = zonedDateTimeFromMiPermitDateTime(mpdt);
                    if (zdt == null) return null;
                    return zdt.toString({timeZoneName:"never"});
                }

                const rows = Array.from(document.querySelectorAll("#tblVisitorsCurrentBody tr"));
                for (const row of rows) {

                    const innerTextForCellIdStartsWith = function(startsWith){
                        const cell = row.querySelector("[id^="+startsWith+"]");
                        return cell ? cell.innerText.trim() : "";
                    }

                    const registration = innerTextForCellIdStartsWith("tdVisitorsCurrentVehicle");
                    const valid = innerTextForCellIdStartsWith("tdVisitorsCurrentValid");
                    const thirdCell = innerTextForCellIdStartsWith("tdVisitorsCurrentRemainingTime");

                    if (!thirdCell.includes("Active")) continue;

                    const parts = thirdCell.split("\n");
                    const remaining_time = parts.length > 1
                        ? parts[0].trim()
                        : thirdCell;

                    const permitId = innerTextForCellIdStartsWith("tdVisitorsCurrentStayID");
                    const validFrom = haDateTimeFromMiPermitDateTime(innerTextForCellIdStartsWith("tdVisitorsCurrentDateFrom"));
                    const validTo = haDateTimeFromMiPermitDateTime(innerTextForCellIdStartsWith("tdVisitorsCurrentDateTo"));

                    results.push({
                        permitId,
                        registration,
                        valid,
                        remaining_time,
                        validFrom,
                        validTo,
                        status: "Active"
                    });
                }
                return results;
            }
        """)

        _LOGGER.debug("Scraped %d active permit(s)", len(rows))
        return rows

    async def _fill_permit_form(
        self,
        cdp: CDPSession,
        registration: str,
        permit_type: str,
        duration: int,
    ) -> None:
        """Fill in the visitor permit pseudo-form."""
        await cdp.wait_for_element("#VisitorVRM", timeout=ELEMENT_TIMEOUT)
        await cdp.fill("#VisitorVRM", registration)

        # Find and select the first matching permit type option. The pattern
        # is compiled with JavaScript's RegExp (not Python's re), since that's
        # what actually runs; the two accept different syntax.
        result = await cdp.evaluate(
            r"""
            (pattern) => {
                let re;
                try {
                    re = new RegExp(pattern);
                } catch (e) {
                    return {invalid: e.message};
                }
                const select = document.querySelector("#VisitorPermitType");
                if (!select) return {available: []};
                for (const opt of select.options) {
                    if (re.test(opt.text)) {
                        select.value = opt.value;
                        select.dispatchEvent(new Event("change", {bubbles: true}));
                        return {matched: opt.text};
                    }
                }
                return {
                    available: Array.from(select.options)
                        .map(o => o.text.trim())
                        .filter(t => t),
                };
            }
        """,
            arg=permit_type,
        )

        if "invalid" in result:
            raise MiPermitError(
                f"Invalid permit_type regex '{permit_type}': {result['invalid']}"
            )
        if "matched" not in result:
            available = "; ".join(result["available"]) or "none"
            raise MiPermitError(
                f"No permit type matching '{permit_type}' found "
                f"(available: {available})"
            )
        _LOGGER.debug("Matched permit type option: %s", result["matched"])

        await cdp.wait_for_element("#VisitorSpanLength", timeout=ELEMENT_TIMEOUT)

        # Select the duration
        duration_set = await cdp.evaluate(
            r"""
            (hours) => {
                const select = document.querySelector("#VisitorSpanLength");
                if (!select) return false;
                select.value = String(hours);
                select.dispatchEvent(new Event("change", {bubbles: true}));
                return select.value === String(hours);
            }
        """,
            arg=duration,
        )

        if not duration_set:
            raise MiPermitError(
                f"Duration '{duration}' hours not available in permit duration select"
            )

        # Click the Continue button
        clicked = await cdp.evaluate(r"""
            () => {
                // Prefer the button wired to MiPermit's validation handler;
                // fall back to any button whose label is exactly "Continue".
                const btn = document.querySelector(
                    "button[onclick*='validateVisitorPermit']"
                ) || Array.from(document.querySelectorAll("button, input[type='button']"))
                    .find(el => (el.value || el.innerText || "").trim() === "Continue");
                if (!btn) return false;
                btn.click();
                return true;
            }
        """)

        if not clicked:
            raise MiPermitError("Could not find the Continue button on the permit form")

        _LOGGER.debug(
            "Filled permit form: reg=%s type=%s duration=%sh",
            registration,
            permit_type,
            duration,
        )

    async def _confirm_modal(self, cdp: CDPSession) -> None:
        """Wait for the confirmation modal and click Confirm."""
        await cdp.wait_for_element("#cmdConfirmVisitor", timeout=ELEMENT_TIMEOUT)
        cdp.clear_events()
        # From here on the permit may have been issued, even if the click
        # call itself appears to fail.
        self._confirm_clicked = True
        await cdp.click("#cmdConfirmVisitor")
        # The permit has (probably) been issued by this point, so don't fail the
        # whole call just because no load event arrived — fall through and
        # scrape whatever the page now shows.
        try:
            await cdp.wait_for_load(timeout=NAV_TIMEOUT)
            _LOGGER.debug("Confirmed permit modal, page reloaded")
        except TimeoutError:
            _LOGGER.warning(
                "No page load seen after confirming permit; scraping current page"
            )
        await cdp.wait_for_permits_or_empty(timeout=ELEMENT_TIMEOUT)


# ---------------------------------------------------------------------------
# CDP session implementation
# ---------------------------------------------------------------------------


class CDPSession:
    """Minimal async CDP client for driving a remote Browserless Chrome instance.

    Opens a WebSocket connection to Browserless, creates a fresh browser
    target (tab), and exposes navigate / wait / evaluate / fill / click helpers.

    Use as an async context manager:
        async with CDPSession(http_session, cdp_url) as cdp:
            await cdp.navigate("https://example.com")
    """

    def __init__(self, http: aiohttp.ClientSession, browserless_url: str) -> None:
        """Prepare a session; nothing connects until the context is entered."""
        self._http = http
        self._browserless_url = browserless_url
        # aiohttp websocket connection to the tab
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._msg_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._events: asyncio.Queue = asyncio.Queue()
        self._listener_task: asyncio.Task | None = None
        # Set by the listener when the tab websocket goes away
        self._connection_lost: CannotConnect | None = None

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    async def __aenter__(self) -> Self:
        """Open a Browserless tab and connect to it."""
        await self._connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close the tab and the connection."""
        await self._disconnect()

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def clear_events(self) -> None:
        """Discard queued CDP events.

        Call this immediately before an action that triggers a navigation, so
        that the following wait_for_load() waits for *that* navigation rather
        than returning on a stale Page.loadEventFired from an earlier page.
        """
        while True:
            try:
                self._events.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def navigate(self, url: str) -> None:
        """Navigate to a URL and wait for the page to load."""
        self.clear_events()
        await self._send("Page.navigate", {"url": url})
        await self.wait_for_load(timeout=NAV_TIMEOUT)

    async def wait_for_load(self, timeout: float = NAV_TIMEOUT) -> None:
        """Wait until the page fires a loadEventFired CDP event."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            self._raise_if_lost()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for page load")
            try:
                event = await asyncio.wait_for(
                    self._events.get(), timeout=min(remaining, 1.0)
                )
                if event.get("method") == "Page.loadEventFired":
                    return
            except TimeoutError:
                # No event in this slice — check deadline and loop
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Timed out waiting for page load") from None

    async def wait_for_url_contains(
        self, fragment: str, timeout: float = NAV_TIMEOUT
    ) -> None:
        """Poll the current page URL until it contains `fragment`."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result = await self._send(
                "Runtime.evaluate",
                {
                    "expression": "window.location.href",
                    "returnByValue": True,
                },
            )
            current = result.get("result", {}).get("value", "")
            if fragment in current:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for URL to contain '{fragment}'. "
                    f"Current URL: {current}"
                )
            await asyncio.sleep(POLL_INTERVAL)

    async def wait_for_element(
        self, selector: str, timeout: float = ELEMENT_TIMEOUT
    ) -> None:
        """Poll until document.querySelector(selector) returns a non-null node."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result = await self._send(
                "Runtime.evaluate",
                {
                    "expression": f"!!document.querySelector({json.dumps(selector)})",
                    "returnByValue": True,
                },
            )
            if result.get("result", {}).get("value") is True:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"Timed out waiting for element '{selector}'")
            await asyncio.sleep(POLL_INTERVAL)

    async def wait_for_permits_or_empty(self, timeout: float = ELEMENT_TIMEOUT) -> bool:
        """Wait for the permits table or the "no permits" alert.

        Returns True if the permits table is present, False if the page shows
        the empty-state alert. Raises asyncio.TimeoutError if neither appears.
        """
        expression = r"""
            (() => {
                if (document.querySelector("#tblVisitorsCurrentBody")) return "table";
                const empty = Array.from(
                    document.querySelectorAll(".alert.alert-info")
                ).some(el => /no permits to show/i.test(el.innerText));
                return empty ? "empty" : null;
            })()
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result = await self._send(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "returnByValue": True,
                },
            )
            state = result.get("result", {}).get("value")
            if state == "table":
                return True
            if state == "empty":
                return False
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(
                    "Timed out waiting for permits table or 'no permits' message"
                )
            await asyncio.sleep(POLL_INTERVAL)

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        """Evaluate a JS expression in the page context and return its value.

        If `arg` is provided it is passed as the first argument to a function
        expression (the expression must be a function literal, e.g. "(x) => ...").
        """
        if arg is not None:
            # Wrap scalar/list/dict arg as JSON and call the function
            call_expr = f"({expression})({json.dumps(arg)})"
        else:
            call_expr = f"({expression})()"

        result = await self._send(
            "Runtime.evaluate",
            {
                "expression": call_expr,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )

        # Surface JS exceptions as Python errors
        if "exceptionDetails" in result:
            detail = result["exceptionDetails"]
            msg = detail.get("exception", {}).get("description") or detail.get(
                "text", "Unknown JS error"
            )
            raise MiPermitError(f"JavaScript error in page: {msg}")

        return result.get("result", {}).get("value")

    async def fill(self, selector: str, value: str) -> None:
        """Set an input's value and fire input/change events."""
        await self.evaluate(
            r"""
            (args) => {
                const el = document.querySelector(args.selector);
                if (!el) throw new Error("Element not found: " + args.selector);
                el.value = args.value;
                el.dispatchEvent(new Event("input", {bubbles: true}));
                el.dispatchEvent(new Event("change", {bubbles: true}));
            }
        """,
            arg={"selector": selector, "value": value},
        )

    async def click(self, selector: str) -> None:
        """Click an element identified by CSS selector."""
        await self.evaluate(
            r"""
            (selector) => {
                const el = document.querySelector(selector);
                if (!el) throw new Error("Element not found: " + selector);
                el.click();
            }
        """,
            arg=selector,
        )

    # ------------------------------------------------------------------
    # Internal CDP wiring
    # ------------------------------------------------------------------

    async def _connect(self) -> None:
        """Open a tab in Browserless, connect to it, and enable Page/Runtime.

        Every step is bounded by CONNECT_TIMEOUT. If any step fails, whatever
        was opened so far (the tab, either websocket, the listener) is closed
        again before CannotConnect is raised, since __aexit__ won't run when
        __aenter__ fails.
        """
        # Browserless exposes a CDP endpoint at /chromium (v2) or / (v1).
        # We connect at the browser level then open a fresh target (tab).
        base = self._browserless_url.rstrip("/")
        browser_ws_url = base + "/chromium"
        browser_ws: Any = None
        target_id: str | None = None
        step = f"connecting to Browserless at {browser_ws_url}"

        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                browser_ws = await self._http.ws_connect(browser_ws_url)

                step = "creating a browser tab"
                result = await _browser_request(
                    browser_ws, 1, "Target.createTarget", {"url": "about:blank"}
                )
                target_id = result["targetId"]

                step = "attaching to the browser tab"
                await _browser_request(
                    browser_ws,
                    2,
                    "Target.attachToTarget",
                    {"targetId": target_id, "flatten": True},
                )

                # Browserless exposes per-target endpoints under
                # /devtools/page/<targetId>
                tab_ws_url = f"{base}/devtools/page/{target_id}"
                step = f"connecting to CDP tab at {tab_ws_url}"
                self._ws = await self._http.ws_connect(tab_ws_url)
                self._listener_task = asyncio.create_task(self._listen())

                step = "enabling CDP domains"
                await self._send("Page.enable")
                await self._send("Runtime.enable")
        except BaseException as exc:
            # Also clean up on cancellation (e.g. the overall service timeout)
            await self._disconnect()
            if browser_ws is not None:
                if target_id is not None:
                    await _close_quietly(
                        _browser_request(
                            browser_ws,
                            3,
                            "Target.closeTarget",
                            {"targetId": target_id},
                        )
                    )
                await _close_quietly(browser_ws.close())
            if not isinstance(exc, Exception):
                raise
            if isinstance(exc, TimeoutError) and not str(exc):
                exc = TimeoutError(f"timed out after {CONNECT_TIMEOUT:g}s")
            raise CannotConnect(f"Failed while {step}: {exc}") from exc

        await _close_quietly(browser_ws.close())

    async def _disconnect(self) -> None:
        """Close the tab, the CDP WebSocket, and the listener task.

        Safe to call on a partially-connected session. Never raises.
        """
        if self._ws is not None and self._connection_lost is None:
            # Best effort: don't leave the tab open in Browserless
            await _close_quietly(self._send("Page.close", timeout=CLOSE_TIMEOUT))
        if self._listener_task:
            self._listener_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listener_task
            self._listener_task = None
        if self._ws is not None:
            await _close_quietly(self._ws.close())
            self._ws = None

    async def _listen(self) -> None:
        """Background task: route incoming CDP messages to waiting futures or event queue.

        When the connection ends for any reason other than _disconnect()
        cancelling this task, every outstanding command fails immediately
        with CannotConnect, as does every later one.
        """
        reason = "connection to the browser closed"
        try:
            # Iteration stops when the websocket closes
            async for ws_msg in self._ws:
                if ws_msg.type == aiohttp.WSMsgType.ERROR:
                    reason = f"lost connection to the browser: {ws_msg.data}"
                    break
                if ws_msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch(ws_msg.data)
        except Exception as exc:  # noqa: BLE001
            reason = f"lost connection to the browser: {exc}"
        _LOGGER.debug("CDP listener exiting: %s", reason)

        self._connection_lost = CannotConnect(reason)
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(self._connection_lost)

    def _dispatch(self, raw: str) -> None:
        """Route one CDP message to its waiting command, or the event queue."""
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        if "id" not in msg:
            # Unsolicited event (e.g. Page.loadEventFired)
            self._events.put_nowait(msg)
            return

        # Response to a command we sent
        fut = self._pending.pop(msg["id"], None)
        if fut is None or fut.done():
            return
        if "error" in msg:
            error = msg["error"].get("message", msg["error"])
            fut.set_exception(MiPermitError(f"CDP error: {error}"))
        else:
            fut.set_result(msg.get("result", {}))

    def _raise_if_lost(self) -> None:
        """Raise CannotConnect if the CDP connection has gone away."""
        if self._connection_lost is not None:
            raise self._connection_lost

    async def _send(
        self,
        method: str,
        params: dict | None = None,
        timeout: float = NAV_TIMEOUT,
    ) -> dict:
        """Send a CDP command and await its response."""
        self._raise_if_lost()
        self._msg_id += 1
        msg_id = self._msg_id
        payload = {"id": msg_id, "method": method, "params": params or {}}

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut

        try:
            await self._ws.send_str(json.dumps(payload))
        except Exception as exc:
            self._pending.pop(msg_id, None)
            raise CannotConnect(
                f"Could not send CDP command '{method}': {exc}"
            ) from exc

        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            self._pending.pop(msg_id, None)
            raise TimeoutError(f"CDP command '{method}' timed out") from exc


async def _browser_request(
    ws: aiohttp.ClientWebSocketResponse, msg_id: int, method: str, params: dict
) -> dict:
    """Send a command on a browser-level websocket and return its result.

    Events and unrelated messages arriving in the meantime are skipped.
    """
    await ws.send_str(json.dumps({"id": msg_id, "method": method, "params": params}))
    while True:
        ws_msg = await ws.receive()
        if ws_msg.type == aiohttp.WSMsgType.ERROR:
            raise ws_msg.data
        if ws_msg.type in (
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        ):
            raise CannotConnect("Browserless closed the connection")
        if ws_msg.type != aiohttp.WSMsgType.TEXT:
            continue
        msg = json.loads(ws_msg.data)
        if msg.get("id") != msg_id:
            continue
        if "error" in msg:
            raise MiPermitError(
                f"{method} failed: {msg['error'].get('message', msg['error'])}"
            )
        return msg.get("result", {})


async def _close_quietly(awaitable: Any) -> None:
    """Await a cleanup step, bounded by CLOSE_TIMEOUT, ignoring any error."""
    try:
        async with asyncio.timeout(CLOSE_TIMEOUT):
            await awaitable
    except Exception:  # noqa: BLE001
        pass
