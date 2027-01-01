"""The door of the public demo: how much all visitors together may ask, and whether it is ready.

``Gate`` stands before the routes, the body of a request and the database. The limits of a key
(``app.crm_keys``) still count behind it; these hold when those cannot: for pages without a key and
for visitors the full table of counters has no room for.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar

import psycopg
from fastapi import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import http_pool, public_demo, ratelimit
from app.errors import error_response

log = logging.getLogger(__name__)
# Requests a minute, pages and files included: of one visitor and of all of them together.
VISITOR_RL, TOTAL_RL = 300, 3000
# Requests answered at once, and how many more wait for a place and how long. A browser asks for
# all files of the screen at the same moment, so a short queue, not a refusal.
ACTIVE, WAITING, WAIT_S = 16, 128, 3.0
# One request never holds its place longer, a body that never arrives included.
REQUEST_S = 10.0
# The database is asked at most this often, however many visitors ask for the health.
READY_TTL_S = 10.0

# Set while a request is inside: the screen calls /crm/v1 through the same application, and that
# inner call is a part of a request already counted.
_inside: ContextVar[bool] = ContextVar("public_gate_inside", default=False)


class Gate:
    """429 over a limit, 503 when the demo is busy; everything else passes."""

    def __init__(self, app: ASGIApp, *, visitor_rl: int = VISITOR_RL, total_rl: int = TOTAL_RL,
                 active: int = ACTIVE, waiting: int = WAITING, wait_s: float = WAIT_S,
                 request_s: float = REQUEST_S) -> None:
        self.app = app
        self._visitor_rl, self._total_rl = visitor_rl, total_rl
        self._places = asyncio.Semaphore(active)
        self._max_waiting, self._waiting = waiting, 0
        self._wait_s, self._request_s = wait_s, request_s
        # A table of its own: the counter of everybody is its first key and never lacks room.
        self._limiter = ratelimit.Limiter()
        self._limiter.admit_untracked = True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _inside.get():
            await self.app(scope, receive, send)
            return
        visitor = f"visitor:{ratelimit.client_ip(Request(scope))}"
        if self._limiter.hit_all((("all", self._total_rl), (visitor, self._visitor_rl)),
                                 mandatory=True):
            await _refusal(429, "RATE_LIMITED", "too many requests", 60)(scope, receive, send)
            return
        if not await self._enter():
            await _refusal(503, "BUSY", "the demo is busy, try again", 5)(scope, receive, send)
            return
        token = _inside.set(True)
        try:
            await self._answer(scope, receive, send)
        finally:
            _inside.reset(token)
            self._places.release()

    async def _enter(self) -> bool:
        """Take a place, waiting a little for one; False when there is none."""
        if self._places.locked() and self._waiting >= self._max_waiting:
            return False
        self._waiting += 1
        try:
            async with asyncio.timeout(self._wait_s):
                await self._places.acquire()
            return True
        except TimeoutError:
            return False
        finally:
            self._waiting -= 1

    async def _answer(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def noted(message: Message) -> None:
            nonlocal started
            started = True
            await send(message)

        try:
            async with asyncio.timeout(self._request_s) as deadline:
                await self.app(scope, receive, noted)
        except TimeoutError:
            if started or not deadline.expired():
                raise
            await _refusal(503, "BUSY", "the request took too long", 5)(scope, receive, send)


def _refusal(status: int, code: str, message: str, retry_s: int) -> JSONResponse:
    return JSONResponse(error_response(code, message), status_code=status,
                        headers={"Cache-Control": "no-store", "Retry-After": str(retry_s)})


_checked: tuple[float, bool] | None = None
_checking = asyncio.Lock()


def _probe() -> bool:
    try:
        http_pool.database().on_connection(public_demo.check_connection)
    except (psycopg.Error, RuntimeError) as exc:
        # The type only: a message of the database may quote a value.
        log.warning("public demo: not ready (%s)", type(exc).__name__)
        return False
    return True


async def ready() -> bool:
    """Whether the pool of the API reaches a database that holds the demo seed and nothing else,
    as of at most ``READY_TTL_S`` seconds ago."""
    global _checked
    async with _checking:
        if _checked is None or time.monotonic() - _checked[0] >= READY_TTL_S:
            ok = await asyncio.to_thread(_probe)
            _checked = (time.monotonic(), ok)
        return _checked[1]
