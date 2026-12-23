"""HTTP helpers shared by the routers: limits, no-store, the scope dependency."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Header, Request

from app.crm_keys import CrmKey, require_key
from app.errors import AppError
from app.ratelimit import client_ip, rate_limited

__all__ = ["_NO_STORE", "_guard", "client_ip", "mask_email", "rate_limited", "require_scope"]

_NO_STORE = {"Cache-Control": "no-store"}


def _guard(request: Request, bucket: str, limit: int) -> None:
    """429 when this IP is over ``limit`` requests per minute in ``bucket``."""
    if rate_limited(f"{bucket}:{client_ip(request)}", limit):
        raise AppError(429, "RATE_LIMITED", "too many requests", headers=_NO_STORE)


def require_scope(scope: str) -> Callable[[Request, str], Awaitable[CrmKey]]:
    """A route dependency: a Bearer key with ``scope`` (429 per IP first, 401, 403)."""

    async def dependency(request: Request,
                         authorization: str = Header("", alias="Authorization")) -> CrmKey:
        return await require_key(request, authorization, scope)

    return dependency


def _mask_part(part: str) -> str:
    # Short parts are masked whole; the mask length never tells the real one.
    return (part[:2] if len(part) >= 4 else "") + "***"


def mask_email(mail: str) -> str | None:
    """``an***@ex***.com``: 2 chars of the local part and of the first domain label
    (parts shorter than 4 masked whole), the TLD kept; None without a TLD."""
    local, _, domain = mail.rpartition("@")
    labels = domain.split(".")
    if not local or len(labels) < 2 or not labels[0] or not labels[-1]:
        return None
    return f"{_mask_part(local)}@{_mask_part(labels[0])}.{labels[-1]}"
