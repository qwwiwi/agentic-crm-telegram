"""Archive of the founder's personal DMs with CRM people.

A local DM watcher pushes the messages; the card, the timeline and the debts read
the real dialog. Endpoints (scoped agent keys, ``app.crm_keys``):

  * POST /crm/ingest/dm-messages   ``agent:dm-archive:write``
        {items:[{chat_tg_id, msg_id, author, text, media_kind, sent_at}] ≤ 500,
         chat_status?:[{tg_id, status, covered_through?, checked_at?}] ≤ 500}
        → {accepted, inserted_or_ignored, unknown, unknown_tg_ids,
           chat_status_stored, chat_status_unknown}
  * GET  /crm/ingest/lead-messages ``agent:dm-archive:read``
        ?application_id=…&limit≤200&before_msg_id=… → newest first

GUARD (server side, the watcher is not trusted for it): an item is stored ONLY
when its chat_tg_id is the Telegram id of a CRM person (CRM F2) – a
main-stream application, a webinar registration, a main-stream order's bind_tg or,
with CRM_PERSON_READS, a live tg identity of the people layer
(``db.crm_person_tg_ids``) – AND not a team / test account
(``settings.crm_team_tg_ids``, the same list the CRM drops); any other
chat is dropped, counted in ``unknown`` and never reaches the DB. No media files — a
photo / voice / document arrives as media_kind='media' plus its caption.

Rows are immutable and the insert is idempotent ((chat_tg_id, msg_id) unique,
ignore-duplicates), so the watcher may re-send overlapping windows freely.

CRM F4 (CRM_CONTACTS): after the insert the stored batch is
reconciled with the agents' contact permits by text_sha256 (the server hashes
the founder messages itself; ``crm_contacts.reconcile_archived``): a match
confirms the permit, our message without one becomes an ``unlogged_outbound``
debt. Best effort – a failure never changes this answer.

CRM F2: the optional ``chat_status`` is the archiver's verdict per
chat – 'covered' (a completed pass, history held up to ``covered_through``, possibly
0 messages) or 'no_dialog' (telegram-chip: chat_not_found). The CRM counts a chat
with a verdict as archived (no blind spot) whatever its application. Same guard as
the messages (a chat the guard does not admit is dropped); upserted forward in time
only (``crm_dm_chat_status_upsert``). A payload without it works as before.

PRIVACY: message texts are NEVER logged — not here, not in ``app.db`` (errors are
sanitized to table + status). Only counts go to the log.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app import crm_contacts, db
from app.crm_http import _NO_STORE, client_ip, rate_limited, require_scope
from app.crm_keys import SCOPE_DM_ARCHIVE_READ, SCOPE_DM_ARCHIVE_WRITE
from app.errors import AppError

logger = logging.getLogger(__name__)

TEXT_MAX = 4096  # = the DB check (char_length(text) <= 4096)
MAX_ITEMS = 500
PAGE_MAX = 200
PAGE_DEFAULT = 50
_TG_MAX = 1 << 53

router = APIRouter(prefix="/crm/ingest", tags=["ingest"])


# ── Write (DM watcher) ────────────────────────────────────────────────────────

class CrmDmMessage(BaseModel):
    chat_tg_id: int = Field(gt=0, lt=_TG_MAX)
    msg_id: int = Field(gt=0, lt=_TG_MAX)
    author: Literal["lead", "founder"]
    text: str = ""
    media_kind: Literal["media"] | None = None
    sent_at: AwareDatetime
    # the message is a forward. Optional; any value but false / null means
    # «yes» (never a 4xx). Archived as a flag.
    forwarded: Any = None

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        # Postgres text rejects NUL; over the DB cap → truncate, never reject.
        return value.replace("\x00", "")[:TEXT_MAX]


class CrmDmChatStatus(BaseModel):
    """The archiver's verdict on one chat (CRM F2)."""

    tg_id: int = Field(gt=0, lt=_TG_MAX)
    status: Literal["covered", "no_dialog"]
    covered_through: AwareDatetime | None = None  # 'covered' only
    checked_at: AwareDatetime | None = None  # default: the server's now()


class CrmDmMessagesRequest(BaseModel):
    items: list[CrmDmMessage] = Field(max_length=MAX_ITEMS)
    # Optional and additive: a payload without it behaves exactly as before.
    chat_status: list[CrmDmChatStatus] = Field(default_factory=list,
                                                    max_length=MAX_ITEMS)


class CrmDmMessagesResponse(BaseModel):
    ok: bool = True
    accepted: int  # items received
    inserted_or_ignored: int  # rows sent to the DB (new or already stored)
    unknown: int  # items dropped: not a CRM person's chat, or a team account
    unknown_tg_ids: int  # distinct dropped chats
    # Only when the request carried chat_status (an old payload gets the old body).
    chat_status_stored: int | None = None  # rows applied (an older verdict is ignored)
    chat_status_unknown: int | None = None  # rows dropped by the guard


def _row(m: CrmDmMessage) -> dict[str, Any]:
    """One DB row — every row has the SAME keys (PostgREST bulk insert)."""
    return {"chat_tg_id": m.chat_tg_id, "msg_id": m.msg_id, "author": m.author,
            "text": m.text, "media_kind": m.media_kind,
            "sent_at": m.sent_at.isoformat(),
            "forwarded": m.forwarded is not None and m.forwarded is not False}


def _status_row(c: CrmDmChatStatus) -> dict[str, Any]:
    """One chat verdict for ``crm_dm_chat_status_upsert`` (absent keys = defaults)."""
    row: dict[str, Any] = {"tg_id": c.tg_id, "status": c.status}
    if c.covered_through is not None:
        row["covered_through"] = c.covered_through.isoformat()
    if c.checked_at is not None:
        row["checked_at"] = c.checked_at.isoformat()
    return row


async def _store(items: list[CrmDmMessage]) -> int:
    """Archive the messages of admitted chats; returns how many were sent to the DB."""
    rows = [_row(m) for m in items]
    sent = await db.insert_crm_dm_messages(rows)
    # CRM F4 (CRM_CONTACTS): our messages against the contact permits by
    # text_sha256 – best effort, never changes the answer.
    await crm_contacts.reconcile_archived(rows)
    return sent


@router.post("/dm-messages", response_model=CrmDmMessagesResponse,
             response_model_exclude_none=True,
             dependencies=[Depends(require_scope(SCOPE_DM_ARCHIVE_WRITE))])
async def crm_dm_messages(req: CrmDmMessagesRequest,
                          request: Request) -> CrmDmMessagesResponse:
    """Archive DM messages of CRM people. Idempotent, immutable rows."""
    if rate_limited(f"crmdmmsg:{client_ip(request)}", 60):
        raise AppError(429, "RATE_LIMITED", "too many requests")
    # Last copy of a (chat, msg) inside one batch wins, before anything reads it.
    items = list({(m.chat_tg_id, m.msg_id): m for m in req.items}.values())
    chats = {m.chat_tg_id for m in items}
    # CRM people only; team chats are never archived (the CRM coverage reads the
    # same rule); one read for the messages' and the verdicts' chats.
    admitted = await db.crm_dm_archived_tg_ids(
        list(chats | {c.tg_id for c in req.chat_status}))
    sent = await _store([m for m in items if m.chat_tg_id in admitted])
    dropped = chats - admitted
    unknown = sum(1 for m in req.items if m.chat_tg_id in dropped)
    # The verdicts, after the messages (a 'covered' chat has its rows by then).
    verdicts = [_status_row(c) for c in req.chat_status if c.tg_id in admitted]
    applied = (await db.upsert_crm_dm_chat_status(verdicts))["applied"] if verdicts else 0
    logger.info("crm dm-messages: accepted=%d stored=%d unknown=%d chats=%d "
                "chat_status=%d/%d", len(req.items), sent, unknown, len(dropped),
                applied, len(req.chat_status))
    return CrmDmMessagesResponse(
        accepted=len(req.items), inserted_or_ignored=sent, unknown=unknown,
        unknown_tg_ids=len(dropped),
        chat_status_stored=applied if req.chat_status else None,
        chat_status_unknown=len(req.chat_status) - len(verdicts) if req.chat_status else None)


# ── Read ──────────────────────────────────────

class CrmDmMessageView(BaseModel):
    msg_id: int
    author: str
    text: str
    media_kind: str | None
    sent_at: str


class CrmLeadMessagesResponse(BaseModel):
    ok: bool = True
    application_id: str
    tg_id: int | None
    messages: list[CrmDmMessageView]
    # Pass as before_msg_id for the next (older) page; null = no more pages.
    next_before_msg_id: int | None


async def _lead_messages(application_id: str, limit: int,
                         before_msg_id: int | None) -> CrmLeadMessagesResponse:
    try:
        aid = str(uuid.UUID(application_id.strip()))
    except ValueError:
        raise AppError(404, "APPLICATION_NOT_FOUND", "application not found") from None
    app_row = await db.crm_application_by_id(aid)
    if not app_row:
        raise AppError(404, "APPLICATION_NOT_FOUND", "application not found")
    try:
        tg_id = int(app_row["tg_id"]) if app_row.get("tg_id") is not None else None
    except (TypeError, ValueError):
        tg_id = None
    if tg_id is None:  # Telegram not linked yet → no dialog to show
        return CrmLeadMessagesResponse(application_id=aid, tg_id=None, messages=[],
                                            next_before_msg_id=None)
    # limit + 1: the extra row only proves that an older page exists.
    rows = await db.crm_dm_chat_page(tg_id, limit + 1, before_msg_id)
    more = len(rows) > limit
    rows = rows[:limit]
    messages = [CrmDmMessageView(msg_id=int(r["msg_id"]), author=str(r["author"]),
                                      text=str(r.get("text") or ""),
                                      media_kind=r.get("media_kind"),
                                      sent_at=str(r["sent_at"])) for r in rows]
    nxt = messages[-1].msg_id if more and messages else None
    return CrmLeadMessagesResponse(application_id=aid, tg_id=tg_id,
                                        messages=messages, next_before_msg_id=nxt)


@router.get("/lead-messages", response_model=CrmLeadMessagesResponse,
            dependencies=[Depends(require_scope(SCOPE_DM_ARCHIVE_READ))])
async def bot_lead_messages(
        request: Request, response: Response,
        application_id: str = Query(max_length=64),
        limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
        before_msg_id: int | None = Query(None, gt=0, lt=_TG_MAX),
) -> CrmLeadMessagesResponse:
    """The lead's DM dialog, newest first. 404 = no such application."""
    response.headers.update(_NO_STORE)
    if rate_limited(f"crmleadmsgs:{client_ip(request)}", 120):
        raise AppError(429, "RATE_LIMITED", "too many requests", headers=_NO_STORE)
    try:
        return await _lead_messages(application_id, limit, before_msg_id)
    except AppError as exc:
        exc.headers = {**(exc.headers or {}), **_NO_STORE}
        raise
