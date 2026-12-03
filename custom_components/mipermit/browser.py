r"""Drives MiPermit's website through a remote browser.

The pages are driven over CDP using CDPSession (cdp.py). All public methods
are async and run on the HA event loop. No executor thread is needed.

Everything that depends on MiPermit's markup (URLs, selectors and text) is
collected in the "MiPermit's pages" block below, so a change to the site
should only need edits there, plus the fake page in tests/test_page_scripts.py.

JavaScript run in the page is written as raw string literals (with an r
prefix), so regexes and escapes such as /\d+/ or "\n" are written exactly as
they would be in a .js file. Keep the r prefix on any new snippet. Selectors
are passed in as arguments rather than written into the snippets.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .cdp import POLL_INTERVAL, CDPSession
from .exceptions import CannotConnect, InvalidCredentials, MiPermitError, SiteTimeout

_LOGGER = logging.getLogger(__name__)

# Seconds (float) used for navigation and element waits
NAV_TIMEOUT = 30.0
ELEMENT_TIMEOUT = 15.0
# Upper bound on a whole service call (login, navigation, form, scrape)
SERVICE_TIMEOUT = 180.0

# One lock per MiPermit account, so activations never overlap
_ACTIVATION_LOCKS: dict[str, asyncio.Lock] = {}

# ---------------------------------------------------------------------------
# MiPermit's pages
# ---------------------------------------------------------------------------

URL_LOGIN = "https://secure.mipermit.com/root/Application/Login.aspx"

# Login page
LOGIN_USERNAME = "#MemberNumber"
LOGIN_PASSWORD = "#PIN"
LOGIN_SUBMIT = "button[type='submit']"
# Visible messages after a rejected login. MiPermit's alert puts its headline
# in a <strong>, followed by password-reset advice.
LOGIN_ERRORS = (
    ".alert-danger, .validation-summary-errors, .field-validation-error, .text-danger"
)
# Once logged in, the URL contains this
URL_ACCOUNT_PART = "AccountManagement"

# Account page: the "Activate Visitor Permit" link
ACTIVATE_LINK = "li#activate a"

# Operator page: one form per car park operator, labelled with its name
OPERATOR_FORMS = 'form[action^="../Application/ModuleLander.aspx"]'
OPERATOR_SUBMIT = 'input[type="submit"], button[type="submit"]'
# Once an operator is chosen, the URL contains this
URL_VISITORS_PART = "VisitorsManagement"

# Visitor permit form
REGISTRATION_INPUT = "#VisitorVRM"
PERMIT_TYPE_SELECT = "#VisitorPermitType"
DURATION_SELECT = "#VisitorSpanLength"
# The Continue button is the one wired to MiPermit's validation handler; if
# that's renamed, fall back to any button labelled exactly CONTINUE_LABEL.
CONTINUE_BUTTON = "button[onclick*='validateVisitorPermit']"
CONTINUE_FALLBACK = "button, input[type='button']"
CONTINUE_LABEL = "Continue"
# The Confirm button in the modal shown after Continue
CONFIRM_BUTTON = "#cmdConfirmVisitor"

# Current permits: a table, or an info alert saying there are none
PERMITS_TABLE = "#tblVisitorsCurrentBody"
NO_PERMITS_ALERT = ".alert.alert-info"
NO_PERMITS_TEXT = "no permits to show"  # matched ignoring case
# Each cell's id starts with one of these
PERMIT_CELLS = {
    "permitId": "tdVisitorsCurrentStayID",
    "registration": "tdVisitorsCurrentVehicle",
    "valid": "tdVisitorsCurrentValid",
    "remaining": "tdVisitorsCurrentRemainingTime",
    "from": "tdVisitorsCurrentDateFrom",
    "to": "tdVisitorsCurrentDateTo",
}
# Text in the remaining-time cell of an active permit
ACTIVE_STATUS = "Active"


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
            await cdp.navigate(URL_LOGIN, timeout=NAV_TIMEOUT)
            await cdp.wait_for_element(LOGIN_USERNAME, timeout=ELEMENT_TIMEOUT)
        except TimeoutError as exc:
            raise SiteTimeout("The MiPermit login page didn't load in time") from exc

        await cdp.fill(LOGIN_USERNAME, self._username)
        await cdp.fill(LOGIN_PASSWORD, self._password)
        cdp.clear_events()
        await cdp.click(LOGIN_SUBMIT)

        # Wait for either the account page or a visible error on the login
        # page, whichever comes first.
        deadline = asyncio.get_running_loop().time() + NAV_TIMEOUT
        while True:
            try:
                state = await cdp.evaluate(
                    r"""
                    (args) => {
                        if (location.href.includes(args.account)) {
                            return {ok: true};
                        }
                        const errors = Array.from(
                            document.querySelectorAll(args.errors)
                        )
                            .filter(el => el.offsetParent !== null)
                            // Prefer the alert's <strong> headline
                            .map(el => (
                                el.querySelector("strong") || el
                            ).innerText.trim())
                            .filter(text => text);
                        return errors.length ? {error: errors.join(" ")} : null;
                    }
                """,
                    arg={"account": URL_ACCOUNT_PART, "errors": LOGIN_ERRORS},
                )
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
        await cdp.wait_for_element(ACTIVATE_LINK, timeout=ELEMENT_TIMEOUT)
        cdp.clear_events()
        await cdp.click(ACTIVATE_LINK)
        await cdp.wait_for_load(timeout=NAV_TIMEOUT)

        # Pick the operator form. Prefer a form with a line of text exactly
        # equal to the operator name (ignoring case and surrounding spaces);
        # otherwise accept a substring match only if it is unambiguous.
        match = await cdp.evaluate(
            r"""
            (args) => {
                const norm = s => s.replace(/\s+/g, " ").trim().toLowerCase();
                const wanted = norm(args.operator);
                const forms = Array.from(document.querySelectorAll(args.forms));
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
            arg={"operator": operator, "forms": OPERATOR_FORMS},
        )

        form_index = match["index"]
        if form_index == -1:
            if match["matches"]:
                raise MiPermitError(
                    f"Car park operator '{operator}' is ambiguous on MiPermit; "
                    f"it matches: {'; '.join(match['matches'])}"
                )
            available = "; ".join(match["available"]) or "none"
            raise MiPermitError(
                f"Car park operator '{operator}' not found on MiPermit "
                f"(available: {available})"
            )

        # Submit that form via JS — avoids needing to click through the DOM
        cdp.clear_events()
        await cdp.evaluate(
            r"""
            (args) => {
                const form = document.querySelectorAll(args.forms)[args.index];
                const btn = form.querySelector(args.submit);
                if (btn) btn.click();
                else form.submit();
            }
        """,
            arg={
                "index": form_index,
                "forms": OPERATOR_FORMS,
                "submit": OPERATOR_SUBMIT,
            },
        )

        await cdp.wait_for_url_contains(URL_VISITORS_PART, timeout=NAV_TIMEOUT)
        await cdp.wait_for_load(timeout=NAV_TIMEOUT)
        _LOGGER.debug("Navigated to VisitorsManagement for operator: %s", operator)

    async def _scrape_active_permits(self, cdp: CDPSession) -> list[dict[str, str]]:
        """Scrape the permits table and return active rows only.

        If there are no permits for the selected date range, MiPermit omits the
        table and shows an "There are no permits to show..." alert instead, so
        we wait for either and return an empty list in the latter case.
        """
        if not await self._wait_for_permits_or_empty(cdp):
            _LOGGER.debug("No permits to show; returning empty list")
            return []

        rows: list[dict] = await cdp.evaluate(
            r"""
            (args) => {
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

                const rows = Array.from(document.querySelectorAll(args.table + " tr"));
                for (const row of rows) {

                    const innerTextForCellIdStartsWith = function(startsWith){
                        const cell = row.querySelector("[id^="+startsWith+"]");
                        return cell ? cell.innerText.trim() : "";
                    }

                    const registration = innerTextForCellIdStartsWith(args.cells.registration);
                    const valid = innerTextForCellIdStartsWith(args.cells.valid);
                    const thirdCell = innerTextForCellIdStartsWith(args.cells.remaining);

                    if (!thirdCell.includes(args.active)) continue;

                    const parts = thirdCell.split("\n");
                    const remaining_time = parts.length > 1
                        ? parts[0].trim()
                        : thirdCell;

                    const permitId = innerTextForCellIdStartsWith(args.cells.permitId);
                    const validFrom = haDateTimeFromMiPermitDateTime(innerTextForCellIdStartsWith(args.cells.from));
                    const validTo = haDateTimeFromMiPermitDateTime(innerTextForCellIdStartsWith(args.cells.to));

                    results.push({
                        permitId,
                        registration,
                        valid,
                        remaining_time,
                        validFrom,
                        validTo,
                        status: args.active
                    });
                }
                return results;
            }
        """,
            arg={
                "table": PERMITS_TABLE,
                "cells": PERMIT_CELLS,
                "active": ACTIVE_STATUS,
            },
        )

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
        await cdp.wait_for_element(REGISTRATION_INPUT, timeout=ELEMENT_TIMEOUT)
        await cdp.fill(REGISTRATION_INPUT, registration)

        # Find and select the first matching permit type option. The pattern
        # is compiled with JavaScript's RegExp (not Python's re), since that's
        # what actually runs; the two accept different syntax.
        result = await cdp.evaluate(
            r"""
            (args) => {
                let re;
                try {
                    re = new RegExp(args.pattern);
                } catch (e) {
                    return {invalid: e.message};
                }
                const select = document.querySelector(args.select);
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
            arg={"pattern": permit_type, "select": PERMIT_TYPE_SELECT},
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

        await cdp.wait_for_element(DURATION_SELECT, timeout=ELEMENT_TIMEOUT)

        # Select the duration
        duration_set = await cdp.evaluate(
            r"""
            (args) => {
                const select = document.querySelector(args.select);
                if (!select) return false;
                select.value = String(args.hours);
                select.dispatchEvent(new Event("change", {bubbles: true}));
                return select.value === String(args.hours);
            }
        """,
            arg={"hours": duration, "select": DURATION_SELECT},
        )

        if not duration_set:
            raise MiPermitError(
                f"Duration '{duration}' hours not available in permit duration select"
            )

        # Click the Continue button
        clicked = await cdp.evaluate(
            r"""
            (args) => {
                const btn = document.querySelector(args.button) ||
                    Array.from(document.querySelectorAll(args.fallback)).find(
                        el => (el.value || el.innerText || "").trim() === args.label
                    );
                if (!btn) return false;
                btn.click();
                return true;
            }
        """,
            arg={
                "button": CONTINUE_BUTTON,
                "fallback": CONTINUE_FALLBACK,
                "label": CONTINUE_LABEL,
            },
        )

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
        await cdp.wait_for_element(CONFIRM_BUTTON, timeout=ELEMENT_TIMEOUT)
        cdp.clear_events()
        # From here on the permit may have been issued, even if the click
        # call itself appears to fail.
        self._confirm_clicked = True
        await cdp.click(CONFIRM_BUTTON)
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
        await self._wait_for_permits_or_empty(cdp)

    async def _wait_for_permits_or_empty(self, cdp: CDPSession) -> bool:
        """Wait for the permits table or the "no permits" alert.

        Returns True if the permits table is present, False if the page shows
        the empty-state alert. Raises TimeoutError if neither appears.
        """
        state = await cdp.poll(
            r"""
            (args) => {
                if (document.querySelector(args.table)) return "table";
                const empty = Array.from(document.querySelectorAll(args.alert))
                    .some(el => el.innerText.toLowerCase().includes(args.text));
                return empty ? "empty" : null;
            }
        """,
            arg={
                "table": PERMITS_TABLE,
                "alert": NO_PERMITS_ALERT,
                "text": NO_PERMITS_TEXT,
            },
            timeout=ELEMENT_TIMEOUT,
            waiting_for="the permits table or 'no permits' message",
        )
        return state == "table"
