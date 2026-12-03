"""CDPSession tests against a fake Browserless server."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import time

import aiohttp
from aiohttp import web
import pytest

from custom_components.mipermit import cdp as cdp_module
from custom_components.mipermit.cdp import CDPSession
from custom_components.mipermit.exceptions import CannotConnect


class FakeBrowserless:
    """Speaks just enough CDP for CDPSession, and records what it was sent.

    Behaviour switches:
      create = "ok" | "error" | "hang"   (reply to Target.createTarget)
      target_id = "T1" | "bad"           ("bad" makes the tab endpoint 404)
      drop_on_evaluate = bool            (close the tab on Runtime.evaluate)
    """

    def __init__(self) -> None:
        self.log: list[str] = []
        self.create = "ok"
        self.target_id = "T1"
        self.drop_on_evaluate = False
        self.url = ""

    async def chromium(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.log.append("browser:open")
        async for msg in ws:
            cmd = json.loads(msg.data)
            method = cmd["method"]
            self.log.append(f"browser:{method}")
            if method == "Target.createTarget":
                if self.create == "hang":
                    continue
                # An unrelated event first, which the client must skip
                await ws.send_json({"method": "Target.targetCreated", "params": {}})
                if self.create == "error":
                    await ws.send_json(
                        {"id": cmd["id"], "error": {"message": "no tabs for you"}}
                    )
                else:
                    await ws.send_json(
                        {"id": cmd["id"], "result": {"targetId": self.target_id}}
                    )
            elif method == "Target.attachToTarget":
                await ws.send_json(
                    {"method": "Target.attachedToTarget", "params": {"sessionId": "S1"}}
                )
                await ws.send_json({"id": cmd["id"], "result": {"sessionId": "S1"}})
            else:
                await ws.send_json({"id": cmd["id"], "result": {}})
        self.log.append("browser:closed")
        return ws

    async def page(self, request: web.Request) -> web.StreamResponse:
        if request.match_info["target_id"] == "bad":
            raise web.HTTPNotFound
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.log.append("tab:open")
        async for msg in ws:
            cmd = json.loads(msg.data)
            method = cmd["method"]
            self.log.append(f"tab:{method}")
            if method == "Runtime.evaluate" and self.drop_on_evaluate:
                await ws.close()
                break
            if method == "Page.close":
                await ws.send_json({"id": cmd["id"], "result": {}})
                await ws.close()
                break
            await ws.send_json({"id": cmd["id"], "result": {"result": {"value": 42}}})
        self.log.append("tab:closed")
        return ws


@pytest.fixture
async def browserless(socket_enabled: None) -> AsyncIterator[FakeBrowserless]:
    """Run FakeBrowserless on localhost (HA's test plugin allows 127.0.0.1)."""
    fake = FakeBrowserless()
    app = web.Application()
    app.router.add_get("/chromium", fake.chromium)
    app.router.add_get("/devtools/page/{target_id}", fake.page)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    fake.url = f"ws://127.0.0.1:{port}"
    yield fake
    await runner.cleanup()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cdp_module, "CONNECT_TIMEOUT", 0.5)
    monkeypatch.setattr(cdp_module, "CLOSE_TIMEOUT", 0.5)


async def until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    """Wait for the server side to catch up (closes land asynchronously)."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.01)


async def test_session_runs_and_cleans_up(browserless, http) -> None:
    async with CDPSession(http, browserless.url) as cdp:
        assert await cdp.evaluate("() => 42") == 42

    await until(lambda: "tab:closed" in browserless.log)
    assert browserless.log[:6] == [
        "browser:open",
        "browser:Target.createTarget",
        "browser:Target.attachToTarget",
        "tab:open",
        "tab:Page.enable",
        "tab:Runtime.enable",
    ]
    assert "tab:Page.close" in browserless.log  # tab closed in Browserless
    assert "browser:closed" in browserless.log


async def test_create_target_error(browserless, http) -> None:
    browserless.create = "error"
    with pytest.raises(CannotConnect, match="creating a browser tab.*no tabs for you"):
        async with CDPSession(http, browserless.url):
            pass
    await until(lambda: "browser:closed" in browserless.log)


async def test_create_target_hangs(browserless, http) -> None:
    browserless.create = "hang"
    with pytest.raises(CannotConnect, match="creating a browser tab.*timed out"):
        async with CDPSession(http, browserless.url):
            pass
    await until(lambda: "browser:closed" in browserless.log)


async def test_tab_refused_closes_target(browserless, http) -> None:
    browserless.target_id = "bad"
    with pytest.raises(CannotConnect, match="connecting to CDP tab"):
        async with CDPSession(http, browserless.url):
            pass
    await until(lambda: "browser:closed" in browserless.log)
    assert "browser:Target.closeTarget" in browserless.log


async def test_dropped_connection_fails_fast(browserless, http) -> None:
    browserless.drop_on_evaluate = True
    async with CDPSession(http, browserless.url) as cdp:
        for step in (
            lambda: cdp.evaluate("() => 1"),
            lambda: cdp.evaluate("() => 2"),
            lambda: cdp.wait_for_load(timeout=10),
        ):
            started = time.monotonic()
            with pytest.raises(CannotConnect, match="connection to the browser closed"):
                await step()
            assert time.monotonic() - started < 1  # not the 30s command timeout


async def test_outer_timeout_during_connect_cleans_up(
    browserless, http, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cdp_module, "CONNECT_TIMEOUT", 5)
    browserless.create = "hang"

    async def connect_with_deadline() -> None:
        async with asyncio.timeout(0.2), CDPSession(http, browserless.url):
            pass

    with pytest.raises(TimeoutError):
        await connect_with_deadline()
    await until(lambda: "browser:closed" in browserless.log)
