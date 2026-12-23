"""Intake: application forms, the Telegram bind, acquisition touches.

How a stranger becomes a CRM person (the people linker does the rest):

  * POST /crm/ingest/applications          an application form of your site
  * POST /crm/ingest/applications/bind-tg  a bot binds the Telegram account that
        opened the form's deep link (first bind wins, the same account again is an
        idempotent 200, another account is 409)
  * POST /crm/ingest/touches               a bot start, a gift claim, an order bind,
        a form signup: enough for a person to exist without an application

All three take a ``crm:write`` key: your site's server or bot calls them, never a
browser. Nothing is sent to anybody from here.
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app import db
from app.crm_http import client_ip, rate_limited, require_scope
from app.crm_keys import SCOPE_WRITE
from app.errors import AppError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/crm/ingest", tags=["ingest"],
                   dependencies=[Depends(require_scope(SCOPE_WRITE))])

_TG_HANDLE_RE = re.compile(r"@?([A-Za-z0-9_]{5,32})")
_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_UTM_VALUE_MAX = 200
_APP_ID_RE = re.compile(
    r"[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_RL_PER_MIN = 600
# Same pattern as the DB check on crm_applications.email: a value EmailStr accepts
# but the DB rejects would otherwise surface as a 500.
_EMAIL_DB_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TG_ID_MAX = 2**63 - 1  # Postgres bigint


def _limit(request: Request) -> None:
    if rate_limited(f"crmforms:{client_ip(request)}", _RL_PER_MIN):
        raise AppError(429, "RATE_LIMITED", "too many requests")


# ── applications ──────────────────────────────────────────────────────────────

def _reject_nul(value: Any) -> None:
    """Raise if any string (incl. nested dict/list values) carries a NUL byte.

    Postgres ``text`` cannot store ``\x00``; without this the insert would 500.
    """
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("NUL bytes are not allowed")
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_nul(key)
            _reject_nul(item)
    elif isinstance(value, list):
        for item in value:
            _reject_nul(item)


class CrmApplicationRequest(BaseModel):
    """The application form of the site."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=2, max_length=100)
    email: EmailStr
    telegram: str | None = Field(default=None, max_length=40)
    role: str = Field(min_length=1, max_length=250)
    business: str = Field(min_length=1, max_length=250)
    task: str = Field(min_length=5, max_length=2000)
    experience: str = Field(min_length=1, max_length=250)
    consent: bool
    website: str | None = Field(default=None, max_length=500)  # honeypot
    utm: dict[str, str] | None = None
    referrer: str | None = Field(default=None, max_length=500)
    source: str = Field(default="preorder", pattern=r"^[a-z0-9_-]{1,40}$")

    @model_validator(mode="before")
    @classmethod
    def _no_nul_bytes(cls, data: Any) -> Any:
        """Reject NUL bytes in every string field up front (→ 400, not a DB 500)."""
        _reject_nul(data)
        return data

    @field_validator("email")
    @classmethod
    def _email_matches_db_check(cls, value: str) -> str:
        """Enforce the DB check pattern so the insert can never violate it."""
        if not _EMAIL_DB_RE.fullmatch(str(value)):
            raise ValueError("email is not valid")
        return value

    @field_validator("referrer")
    @classmethod
    def _http_referrer_only(cls, value: str | None) -> str | None:
        """Keep only absolute http(s) URLs; anything else is silently dropped."""
        if not value:
            return None
        try:
            parts = urlsplit(value)
        except ValueError:
            return None
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
        return value

    @field_validator("telegram")
    @classmethod
    def _normalize_telegram(cls, value: str | None) -> str | None:
        """Normalize a Telegram handle to ``@username``; empty → None."""
        if value is None or value == "":
            return None
        match = _TG_HANDLE_RE.fullmatch(value)
        if not match:
            raise ValueError("telegram must be a Telegram @username (5-32 chars)")
        return f"@{match.group(1)}"

    @field_validator("consent")
    @classmethod
    def _require_consent(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("consent is required")
        return value

    @field_validator("utm")
    @classmethod
    def _filter_utm(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Keep only the 5 known utm_* keys; each value ≤200 chars."""
        if not value:
            return None
        kept: dict[str, str] = {}
        for key in _UTM_KEYS:
            raw = value.get(key)
            if raw is None:
                continue
            if len(raw) > _UTM_VALUE_MAX:
                raise ValueError(f"{key} is longer than {_UTM_VALUE_MAX} chars")
            if raw.strip():
                kept[key] = raw.strip()
        return kept or None


class CrmApplicationResponse(BaseModel):
    ok: bool = True
    id: str


@router.post("/applications", status_code=201, response_model=CrmApplicationResponse)
async def crm_application(req: CrmApplicationRequest,
                          request: Request) -> CrmApplicationResponse:
    """Store an application (every submission is its own row)."""
    _limit(request)
    if req.website:
        # Honeypot filled → a bot. Pretend success, store nothing.
        logger.info("crm application: honeypot hit, dropped")
        return CrmApplicationResponse(id=str(uuid.uuid4()))
    row = await db.insert_crm_application({
        "name": req.name,
        "email": str(req.email).strip().lower(),
        "telegram": req.telegram,
        "role": req.role,
        "business": req.business,
        "task": req.task,
        "experience": req.experience,
        "consent_at": datetime.now(timezone.utc).isoformat(),
        "utm": req.utm or {},
        "referrer": req.referrer or None,
        "source": req.source,
    })
    application_id = str(row.get("id") or "")
    if not application_id:
        raise AppError(502, "APPLICATION_WRITE_FAILED", "could not save the application")
    return CrmApplicationResponse(id=application_id)


class CrmBindTgRequest(BaseModel):
    """A bot binds the Telegram account that opened ``?start=<application id>``."""

    application_id: str = Field(min_length=32, max_length=36)
    tg_id: int = Field(ge=1, le=_TG_ID_MAX)
    tg_username: str | None = Field(default=None, max_length=64)
    first_name: str | None = Field(default=None, max_length=128)

    @model_validator(mode="before")
    @classmethod
    def _no_nul_bytes(cls, data: Any) -> Any:
        """NUL bytes would break the jsonb payload / text columns (→ 400)."""
        _reject_nul(data)
        return data


class CrmBindTgResponse(BaseModel):
    ok: bool = True
    name: str
    already_linked: bool
    # The application's form source ("preorder", ...): the bot
    # picks the founder-DM prefill by it.
    source: str = "preorder"


def _normalize_application_id(raw: str) -> str | None:
    """Accept a dashed uuid or 32 hex chars; return the canonical dashed form."""
    value = raw.strip()
    if not _APP_ID_RE.fullmatch(value):
        return None
    return str(uuid.UUID(value))


def _valid_handle(raw: str | None) -> str | None:
    handle = (raw or "").strip().lstrip("@")
    return handle if re.fullmatch(r"[A-Za-z0-9_]{5,32}", handle) else None


async def _journal_bind(application_id: str, tg_id: int, tg_username: str | None,
                        outcome: str) -> None:
    """Best-effort bind journal: never fails the bind."""
    try:
        await db.log_crm_application_tg_bind(
            application_id=application_id, tg_id=tg_id, tg_username=tg_username,
            outcome=outcome)
    except Exception:  # noqa: BLE001 — the journal is best-effort
        logger.warning("main bind journal write failed", exc_info=True)


async def _resolve_bound(row: dict[str, Any], application_id: str, tg_id: int,
                         tg_username: str | None) -> CrmBindTgResponse | None:
    """``_bind_result`` plus the journal row: same tg → «repeat», other → «conflict»."""
    try:
        result = _bind_result(row, tg_id)
    except AppError:
        await _journal_bind(application_id, tg_id, tg_username, "conflict")
        raise
    if result is not None:
        await _journal_bind(application_id, tg_id, tg_username, "repeat")
    return result


def _bind_result(row: dict[str, Any], tg_id: int) -> CrmBindTgResponse | None:
    """Resolve an already-bound row: same tg → idempotent 200, other tg → 409.

    The 409 stays (first bind wins): ``applications.tg_id`` is an entitlement
    path (the own-application rule), so a rebind by a
    forwarded deep link would move paid access. The 409 carries the
    application's ``source`` so the bot still knows where the lead came from.
    """
    bound = row.get("tg_id")
    if bound is None:
        return None
    if int(bound) != tg_id:
        raise AppError(409, "TG_ALREADY_LINKED",
                       "application is linked to another Telegram account",
                       details={"source": str(row.get("source") or "preorder")})
    return CrmBindTgResponse(name=str(row.get("name") or ""), already_linked=True,
                                  source=str(row.get("source") or "preorder"))


@router.post("/applications/bind-tg", response_model=CrmBindTgResponse)
async def crm_bind_tg(req: CrmBindTgRequest,
                           request: Request) -> CrmBindTgResponse:
    """Bind a Telegram account to an application (first bind wins)."""
    _limit(request)
    application_id = _normalize_application_id(req.application_id)
    if not application_id:
        raise AppError(404, "APPLICATION_NOT_FOUND", "application not found")

    row = await db.crm_application_by_id(application_id)
    if not row:
        raise AppError(404, "APPLICATION_NOT_FOUND", "application not found")
    handle = _valid_handle(req.tg_username)
    already = await _resolve_bound(row, application_id, req.tg_id, handle)
    if already is not None:
        return already

    bound = await db.bind_crm_application_tg(
        application_id=application_id, tg_id=req.tg_id, tg_username=handle)
    if not bound:
        # Lost a concurrent bind race — re-read and resolve against the winner.
        row = await db.crm_application_by_id(application_id)
        if not row:
            raise AppError(404, "APPLICATION_NOT_FOUND", "application not found")
        already = await _resolve_bound(row, application_id, req.tg_id, handle)
        if already is not None:
            return already
        raise AppError(409, "BIND_CONFLICT", "application not bindable")
    await _journal_bind(application_id, req.tg_id, handle, "bound")
    return CrmBindTgResponse(name=str(row.get("name") or ""), already_linked=False,
                             source=str(row.get("source") or "preorder"))


# ── acquisition touches ───────────────────────────────────────────────────────

DEFAULT_SOURCE = "direct"
# A touch stamped further in the future than this is refused (clock skew allowed).
FUTURE_SKEW = timedelta(minutes=10)
# A touch stamped before this is refused (a wrong old stamp would stay the
# person's first touch forever: rows are never updated).
TOUCH_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
_TG_RE = re.compile(r"[0-9]{1,19}")
_SOURCE_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,47}")
_REF_RE = re.compile(r"[A-Za-z0-9:_.-]{1,96}")
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{3,32}")
_EMAIL_RE = re.compile(r"[^@\s,;()<>\"]{1,64}@[^@\s,;()<>\"]{1,189}\.[^@\s,;()<>\".]{2,63}")
_NAME_MAX = 128


def blank(value: Any) -> bool:
    """An absent value: None, empty / whitespace, or a variable a bot platform left
    unsubstituted (``{{ ... }}``)."""
    if value is None:
        return True
    if isinstance(value, str):
        text = value.strip()
        return not text or "{{" in text or "}}" in text
    return False


def _clean_username(value: Any) -> str | None:
    if blank(value):
        return None
    handle = str(value).strip().lstrip("@")
    return handle if _USERNAME_RE.fullmatch(handle) else None


def _clean_name(value: Any) -> str | None:
    if blank(value):
        return None
    name = " ".join(str(value).split())[:_NAME_MAX]
    return name or None


def _clean_phone(value: Any) -> str | None:
    if blank(value):
        return None
    raw = str(value).strip()
    digits = "".join(c for c in raw if c.isdigit())
    if not 5 <= len(digits) <= 20:
        return None
    return ("+" if raw.startswith("+") else "") + digits


def _clean_source(value: Any) -> str:
    if blank(value):
        return DEFAULT_SOURCE
    source = str(value).strip().lower()
    if not _SOURCE_RE.fullmatch(source):
        raise ValueError("source: a ref slug of a-z 0-9 _ . - (up to 48)")
    return source


def _clean_tg(value: Any) -> int | None:
    """A positive integer within bigint: a JSON integer or a string of ASCII
    digits. A fraction, any float, a bool or an out-of-range value is refused,
    never truncated (it would point at another person)."""
    if blank(value):
        return None
    if isinstance(value, bool) or isinstance(value, float) and not math.isfinite(value):
        raise ValueError("tg_id: a Telegram user id")
    if isinstance(value, int):
        tg = value
    elif isinstance(value, str) and _TG_RE.fullmatch(value.strip()):
        tg = int(value.strip())
    else:
        raise ValueError("tg_id: a Telegram user id")
    if not 0 < tg <= _TG_ID_MAX:
        raise ValueError("tg_id: a Telegram user id")
    return tg


def _clean_email(value: Any) -> str | None:
    if blank(value):
        return None
    mail = str(value).strip().lower()
    if len(mail) > 254 or not _EMAIL_RE.fullmatch(mail):
        raise ValueError("email: an e-mail address")
    return mail


def _clean_when(value: Any) -> datetime | None:
    if blank(value):
        return None
    if isinstance(value, datetime):
        at = value
    else:
        try:
            at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("a timestamp: ISO 8601") from None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _not_future(at: datetime | None) -> datetime | None:
    if at is not None and at > datetime.now(timezone.utc) + FUTURE_SKEW:
        raise ValueError("a timestamp in the future")
    return at


def _touch_time(at: datetime | None) -> datetime | None:
    """A touch's time: not in the future, not before ``TOUCH_EPOCH``."""
    at = _not_future(at)
    if at is not None and at < TOUCH_EPOCH:
        raise ValueError("a timestamp before 2026-01-01")
    return at


class CrmTouch(BaseModel):
    """One touch: a bot start, a gift claim, an order bind, a form signup."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["bot_start", "gift_claim", "order_bind", "form_signup"]
    # The caller's stable id of the event (a gift grant id, an order ref, a signup
    # id): stored as ``<kind>:<source_ref>``, so a re-send is a no-op.
    source_ref: str = Field(min_length=1, max_length=96)
    source: str = DEFAULT_SOURCE
    tg_id: int | None = None
    email: str | None = None
    phone: str | None = None
    username: str | None = None
    name: str | None = None
    occurred_at: datetime
    client_created_at: datetime | None = None

    @field_validator("source_ref")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not _REF_RE.fullmatch(v):
            raise ValueError("source_ref: A-Z a-z 0-9 : _ . - (up to 96)")
        return v

    @field_validator("source", mode="before")
    @classmethod
    def _source(cls, v: Any) -> str:
        return _clean_source(v)

    @field_validator("tg_id", mode="before")
    @classmethod
    def _tg(cls, v: Any) -> int | None:
        return _clean_tg(v)

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v: Any) -> str | None:
        return _clean_email(v)

    @field_validator("phone", mode="before")
    @classmethod
    def _phone(cls, v: Any) -> str | None:
        return _clean_phone(v)

    @field_validator("username", mode="before")
    @classmethod
    def _username(cls, v: Any) -> str | None:
        return _clean_username(v)

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, v: Any) -> str | None:
        return _clean_name(v)

    @field_validator("occurred_at", mode="before")
    @classmethod
    def _occurred(cls, v: Any) -> datetime | None:
        return _touch_time(_clean_when(v))

    @field_validator("client_created_at", mode="before")
    @classmethod
    def _when(cls, v: Any) -> datetime | None:
        return _not_future(_clean_when(v))

    @model_validator(mode="after")
    def _contact(self) -> CrmTouch:
        if self.kind != "form_signup" and self.tg_id is None:
            raise ValueError(f"{self.kind}: tg_id is required")
        if self.tg_id is None and self.email is None:
            raise ValueError("a touch needs tg_id or email")
        return self


class TouchResponse(BaseModel):
    status: Literal["ok"] = "ok"
    # False: the same source_ref was already recorded (the first one is kept).
    recorded: bool


async def _record(row: dict[str, Any]) -> bool:
    try:
        out = await db.crm_acq_touch_record(row)
    except db.DatabaseRequestError as exc:
        if exc.code in ("23514", "22P02", "22007", "22008"):
            raise AppError(422, "VALIDATION_ERROR", "touch rejected by the store") from None
        logger.warning("acq touch: store unavailable (%s)", exc.status)
        raise AppError(503, "UNAVAILABLE", "store unavailable, retry") from None
    except httpx.HTTPError:
        logger.warning("acq touch: store unreachable")
        raise AppError(503, "UNAVAILABLE", "store unavailable, retry") from None
    recorded = bool(out.get("recorded"))
    logger.info("acq touch kind=%s source=%s recorded=%s", row["kind"], row["source"], recorded)
    return recorded


def _iso(at: datetime | None) -> str | None:
    return at.astimezone(timezone.utc).isoformat() if at is not None else None


@router.post("/touches", response_model=TouchResponse)
async def record_touch(touch: CrmTouch, request: Request) -> TouchResponse:
    """Record one touch; 200 also for a repeat (``recorded: false``)."""
    _limit(request)
    row = {"source_ref": f"{touch.kind}:{touch.source_ref}", "kind": touch.kind,
           "source": touch.source, "tg_id": touch.tg_id, "email": touch.email,
           "phone": touch.phone, "tg_username": touch.username, "name": touch.name,
           "occurred_at": _iso(touch.occurred_at),
           "client_created_at": _iso(touch.client_created_at)}
    return TouchResponse(recorded=await _record(row))
