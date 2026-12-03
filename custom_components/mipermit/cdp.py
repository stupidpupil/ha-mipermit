r"""A minimal Chrome DevTools Protocol (CDP) client for Browserless Chrome.

Talks CDP directly over WebSockets (via aiohttp, which Home Assistant already
ships), with no dependency on Playwright or any other browser automation
library. Nothing here knows about MiPermit; see browser.py for that.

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

from .exceptions import CannotConnect, MiPermitError

_LOGGER = logging.getLogger(__name__)

# Seconds to wait for a reply to a single CDP command
COMMAND_TIMEOUT = 30.0
# Seconds between checks while polling the page
POLL_INTERVAL = 0.25
# Upper bound on opening the Browserless tab and connecting to it
CONNECT_TIMEOUT = 15.0
# Upper bound on each best-effort cleanup step (closing tabs and sockets)
CLOSE_TIMEOUT = 5.0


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

    async def navigate(self, url: str, *, timeout: float) -> None:
        """Navigate to a URL and wait for the page to load."""
        self.clear_events()
        await self._send("Page.navigate", {"url": url})
        await self.wait_for_load(timeout=timeout)

    async def wait_for_load(self, *, timeout: float) -> None:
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

    async def wait_for_url_contains(self, fragment: str, *, timeout: float) -> None:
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

    async def wait_for_element(self, selector: str, *, timeout: float) -> None:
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

    async def poll(
        self, function: str, arg: Any = None, *, timeout: float, waiting_for: str
    ) -> Any:
        """Call a JS function in the page until it returns a truthy value.

        Returns that value, or raises TimeoutError mentioning `waiting_for`.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            if value := await self.evaluate(function, arg):
                return value
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError(f"Timed out waiting for {waiting_for}")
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
        timeout: float = COMMAND_TIMEOUT,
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
