"""Shared httpx clients of ``app.db`` — one per (event loop, timeout).

    async with http_pool.acquire(15.0) as client:
        resp = await client.get(url)

``acquire`` yields a shared client and does NOT close it on exit. Clients are keyed by
(running event loop, timeout): under pytest-asyncio every test gets a fresh loop, and
loop-scoping prevents «Event loop is closed» reuse errors. Run one long-lived loop per
process and call ``aclose_all()`` on shutdown.

With ``CRM_POSTGREST_URL`` empty (the default) a client answers from the in-process
``app.pgrest`` over ``CRM_DATABASE_URL``; set, it goes to that PostgREST / Supabase.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
from typing import Any

import httpx

from app import pgrest, public_demo
from app.config import settings

logger = logging.getLogger(__name__)

# Generous but bounded: one API worker should never need more parallel sockets
# than this; keepalive covers the common burst case.
_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)

_clients: dict[tuple[int, float], httpx.AsyncClient] = {}


class _RejectAllCookies(http.cookiejar.CookiePolicy):
    """Cookie policy that stores and returns nothing — ever."""

    netscape = True
    rfc2965 = False
    hide_cookie2 = False

    def set_ok(self, cookie: Any, request: Any) -> bool:  # noqa: ARG002
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:  # noqa: ARG002
        return False

    def domain_return_ok(self, domain: Any, request: Any) -> bool:  # noqa: ARG002
        return False

    def path_return_ok(self, path: Any, request: Any) -> bool:  # noqa: ARG002
        return False


def _no_cookie_jar() -> http.cookiejar.CookieJar:
    """A jar that REJECTS every cookie.

    NOTE: pass the RAW CookieJar to httpx — wrapping it in ``httpx.Cookies``
    makes httpx COPY the (empty) contents into a fresh default jar and drop
    the policy.
    """
    return http.cookiejar.CookieJar(policy=_RejectAllCookies())


def database() -> pgrest.PgRest:
    """The pool of this process with the settings of the application."""
    return pgrest.shared(settings.database_url, size=settings.database_pool,
                         read_only=settings.public_demo,
                         check=public_demo.check_connection if settings.public_demo else None)


def _new_client(timeout: float,
                transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """Construct a pool client (factored out so tests can inject a transport)."""
    if transport is None and not settings.postgrest_url:
        transport = pgrest.PgRestTransport(database())
    return httpx.AsyncClient(
        timeout=timeout, limits=_LIMITS, cookies=_no_cookie_jar(), transport=transport,
    )


class _Acquire:
    """Tiny async CM yielding a shared client; never closes it on exit."""

    __slots__ = ("_timeout",)

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout

    async def __aenter__(self) -> httpx.AsyncClient:
        loop_key = id(asyncio.get_running_loop())
        key = (loop_key, self._timeout)
        client = _clients.get(key)
        # getattr: test fakes monkeypatch httpx.AsyncClient and may not
        # implement is_closed; treat them as open.
        if client is None or getattr(client, "is_closed", False):
            client = _new_client(self._timeout)
            _clients[key] = client
        return client

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def acquire(timeout: float) -> _Acquire:
    """Return an async context manager yielding the shared pooled client."""
    return _Acquire(timeout)


async def aclose_all() -> None:
    """Close every pooled client (call on app shutdown and in tests)."""
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 — shutdown must not raise
            logger.warning("http_pool: client close failed", exc_info=True)
