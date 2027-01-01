"""The limits of the public demo for all visitors together (``app.public_gate``), without a database."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from app import crm_api, public_demo, public_gate, ratelimit, ui
from app.config import settings
from app.errors import register_error_handlers
from app.public_gate import Gate


class _Slow:
    """An application that answers when it is told to and counts who is inside."""

    def __init__(self) -> None:
        self.go = asyncio.Event()
        self.inside = self.most = self.bodies = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.inside += 1
        self.most = max(self.most, self.inside)
        try:
            if scope["method"] == "POST":
                while (await receive()).get("more_body"):
                    pass
                self.bodies += 1
            await self.go.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        finally:
            self.inside -= 1


def _ask(app: ASGIApp, address: str = "203.0.113.1") -> Callable[[], Awaitable[int]]:
    async def ask() -> int:
        transport = httpx.ASGITransport(app=app, client=(address, 1))
        async with httpx.AsyncClient(transport=transport, base_url="http://demo") as web:
            return (await web.get("/")).status_code
    return ask


async def test_one_visitor_and_all_together_have_a_limit() -> None:
    slow = _Slow()
    slow.go.set()
    gate = Gate(slow, visitor_rl=3, total_rl=5)
    assert [await _ask(gate, "203.0.113.1")() for _ in range(4)] == [200, 200, 200, 429]
    # What one visitor was refused took nothing from the others: two are left of five.
    assert [await _ask(gate, f"203.0.113.{n}")() for n in (2, 3, 4)] == [200, 200, 429]


async def test_a_full_table_gives_nobody_a_fresh_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    """A flood of addresses: who was counted stays counted, a newcomer gets in under the limit of all."""
    monkeypatch.setattr(ratelimit, "_MAX_KEYS", 4)
    slow = _Slow()
    slow.go.set()
    gate = Gate(slow, visitor_rl=2, total_rl=12)
    active = _ask(gate, "203.0.113.1")
    assert [await active() for _ in range(3)] == [200, 200, 429]
    assert [await _ask(gate, f"198.51.100.{n}")() for n in range(8)] == [200] * 8
    assert await active() == 429
    assert gate._limiters["all"].key_count() == 4
    assert [await _ask(gate, f"192.0.2.{n}")() for n in range(3)] == [200, 200, 429]


def test_the_table_of_the_key_limits_drops_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit, "_MAX_KEYS", 2)
    ratelimit.configure_public_demo(True)
    try:
        def hit(key: str) -> bool:
            return ratelimit.rate_limited(key, 1, mandatory=True)

        assert [hit("active"), hit("active")] == [False, True]
        assert [hit(f"flood {n}") for n in range(5)] == [False] * 5
        assert hit("active") and ratelimit.key_count() == 2
    finally:
        ratelimit.configure_public_demo(False)
    assert ratelimit.rate_limited("one more", 1, mandatory=True)  # a CRM of your own: refused, as before


async def test_only_so_many_are_answered_at_once_and_the_queue_is_short() -> None:
    slow = _Slow()
    gate = Gate(slow, active=2, waiting=1, wait_s=5)
    asked = [asyncio.create_task(_ask(gate)()) for _ in range(5)]
    done, _ = await asyncio.wait(asked, timeout=1, return_when=asyncio.FIRST_COMPLETED)
    await asyncio.sleep(0.05)
    assert sorted(task.result() for task in asked if task.done()) == [503, 503]  # two in, one waits
    slow.go.set()
    assert sorted(await asyncio.gather(*asked)) == [200, 200, 200, 503, 503]
    assert slow.most == 2


async def test_a_wait_for_a_place_is_short() -> None:
    slow = _Slow()
    gate = Gate(slow, active=1, wait_s=0.05)
    first = asyncio.create_task(_ask(gate)())
    await asyncio.sleep(0.01)
    assert await _ask(gate)() == 503
    slow.go.set()
    assert await first == 200 and await _ask(gate)() == 200


async def test_a_body_that_never_ends_gives_its_place_back() -> None:
    slow = _Slow()
    slow.go.set()
    gate = Gate(slow, active=1, request_s=0.05)
    sent: list[int] = []

    async def never() -> dict[str, object]:
        await asyncio.sleep(60)
        return {}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            sent.append(int(str(message["status"])))

    scope = {"type": "http", "method": "POST", "path": "/", "headers": [], "client": ("203.0.113.1", 1)}
    started = time.monotonic()
    await gate(scope, never, send)
    assert sent == [503] and slow.bodies == 0 and time.monotonic() - started < 2
    assert await _ask(gate)() == 200


async def test_the_inner_call_of_the_screen_is_not_counted_twice() -> None:
    """One place and one hit for a request that asks the same application again (``app.ui``)."""
    async def outer(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["path"] == "/":
            transport = httpx.ASGITransport(app=gate)
            async with httpx.AsyncClient(transport=transport, base_url="http://crm.internal") as api:
                assert (await api.get("/inner")).status_code == 200
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    gate = Gate(outer, active=1, total_rl=2, wait_s=0.05)
    assert [await _ask(gate)() for _ in range(3)] == [200, 200, 429]


async def test_the_health_asks_the_database_once_in_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[bool] = []
    answers = iter([True, False])

    def probe() -> bool:
        asked.append(next(answers))
        return asked[-1]

    monkeypatch.setattr(public_gate, "_probe", probe)
    monkeypatch.setattr(public_gate, "_checked", None)
    monkeypatch.setattr(public_gate, "_checking", asyncio.Lock())
    assert await asyncio.gather(*(public_gate.ready() for _ in range(20))) == [True] * 20
    assert asked == [True]
    monkeypatch.setattr(public_gate, "READY_TTL_S", 0.0)
    assert await public_gate.ready() is False  # the database went away or holds something else


# ── what spends the budget of all visitors ───────────────────────────────────

def _site(**limits: int) -> FastAPI:
    """The routes of the API and of the screen behind the gate, without a database."""
    site = FastAPI(openapi_url=None)

    @site.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    register_error_handlers(site)
    site.include_router(crm_api.router)
    conf = settings.model_copy(update={"ui_dir": str(public_demo.UI_DIR), "ui_key": "k", "public_demo": True})
    assert ui.install(site, conf)
    site.add_middleware(Gate, **limits)
    return site


async def _get(site: FastAPI, path: str, address: str) -> int:
    transport = httpx.ASGITransport(app=site, client=(address, 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://demo") as web:
        return (await web.get(path)).status_code


@pytest.mark.parametrize("path", ["/nothing", "/ui/js/nothing.js", "/ui/package.json",
                                  "/crm/v1/nothing", "/crm/v1", "/api/v1/crm/nothing", "/api/v1/nothing",
                                  "/health"])
async def test_an_unknown_route_and_the_health_leave_the_common_budget_alone(path: str) -> None:
    site = _site(visitor_rl=2, total_rl=4)
    asked = [await _get(site, path, f"203.0.113.{n}") for n in (1, 1, 1, 2, 2, 3)]
    # A limit of their own: two of each visitor, four of all together.
    assert [code == 429 for code in asked] == [False, False, True, False, False, True]
    # The budget of the real pages is whole.
    assert [await _get(site, "/ui/", f"198.51.100.{n}") for n in range(5)] == [200] * 4 + [429]


@pytest.mark.parametrize("path", ["/", "/ui/", "/ui/js/main.js", "/ui/js/crm-tags.mjs", "/ui/css/app.css",
                                  "/crm/v1/persons", "/crm/v1/model", "/api/v1/session", "/api/v1/crm/persons"])
async def test_a_route_of_the_demo_spends_the_common_budget(path: str) -> None:
    site = _site(total_rl=2)
    assert 429 not in [await _get(site, path, f"203.0.113.{n}") for n in (1, 2)]
    assert await _get(site, "/ui/", "203.0.113.3") == 429


async def test_visitors_cannot_take_the_healthcheck_of_the_container_away() -> None:
    site = _site(total_rl=2)
    for path in ("/ui/", "/health", "/nothing"):
        assert [await _get(site, path, f"203.0.113.{n}") for n in range(3)][-1] == 429, path
    assert await _get(site, "/health", "127.0.0.1") == 200  # wget inside the container


async def test_one_ipv6_subscriber_is_one_visitor() -> None:
    """A /56 is one client, an IPv4 address written as IPv6 is that IPv4 client."""
    slow = _Slow()
    slow.go.set()
    ratelimit.configure_public_demo(True)
    try:
        gate = Gate(slow, visitor_rl=2)
        same = ["2001:db8:0:1100::1", "2001:db8:0:11ff:ffff::2", "2001:db8:0:1142::3"]
        assert [await _ask(gate, address)() for address in same] == [200, 200, 429]
        assert await _ask(gate, "2001:db8:0:1200::1")() == 200
        mapped = ["::ffff:203.0.113.7", "203.0.113.7", "::ffff:cb00:7107"]
        assert [await _ask(gate, address)() for address in mapped] == [200, 200, 429]
        assert await _ask(gate, "::ffff:203.0.113.8")() == 200
    finally:
        ratelimit.configure_public_demo(False)
