"""CRM API ``/crm/v1``, phase F4 — contacts and the server's anti-spam.

Behind ``CRM_API`` + ``CRM_WRITE`` AND
``CRM_CONTACTS`` (off: every route here answers 404, before the body is
read). Endpoints (``{id}`` = any person_id; the permit lands on its ROOT):

  * POST  /persons/{id}/contact-events  crm:contact  BEFORE writing to a
        person: ``direction=outbound`` runs the check order and answers
        201 ``{contact_event_id, permit_id, state: reserved, expires_at, rule,
        warnings, policy}`` (send now) or a refusal (do NOT send):
        403 CONTACT_BLOCKED, 409 NEVER_WROTE | INBOUND_UNKNOWN | INBOUND_NOT_NEW |
        STALE_VIEW | PERSON_CLOSED | PERSON_POSTPONED | PERSON_BOUGHT_NO_OUTREACH |
        FOLLOWUP_LIMIT | TOO_SOON, 422 OUTSIDE_WINDOW, 429 DAILY_CAP (+
        ``Retry-After``); ``direction=inbound`` logs a reply by e-mail / call /
        other (``ref`` = the message / call id, stored as its sha256 only);
        ``purpose=client_care`` + ``owner_ref`` (the owner's message that
        ordered the send, stored as its sha256 only): service messages to a
        buyer or a person who previously wrote, at any hour. An archived
        lead-authored message counts even with incomplete coverage and no
        reply owed. The same order can cover several messages. Refusals after
        DNC are 409 NEVER_WROTE | INBOUND_UNKNOWN | CLIENT_CARE_PENDING |
        CLIENT_CARE_DUPLICATE_TEXT, 429 CLIENT_CARE_CAP (+ ``Retry-After``);
        ``media`` (``parts: 2``, founder_dm): part 2 is declared, e.g. a
        voice message – the permit echoes ``media`` + ``parts_claimed`` and its
        part 2 is only that media within 2 minutes of part 1; without ``media`` nothing changes;
        SOFT mode – a ``crm:founder`` key, never an
        agent's (``contact_mode``): TOO_SOON, FOLLOWUP_LIMIT, OUTSIDE_WINDOW,
        DAILY_CAP, INBOUND_UNKNOWN (when an inbound of the person is known) and
        PERSON_POSTPONED are warnings – 201
        ``send_allowed: true``, ``warnings: [{code, message, details?,
        next_allowed_at?}]``, ``overridden_rules``, ``override_reason`` (optional
        free text, stored and echoed; OVERRIDE_REASON_MISSING warns without it);
        the permit is always written; ``parts`` ≤ 3. Still refused in soft mode:
        CONTACT_BLOCKED, NEVER_WROTE, PERSON_CLOSED, PERSON_BOUGHT_NO_OUTREACH,
        CLIENT_CARE_*, STALE_VIEW, INBOUND_NOT_NEW, DUPLICATE_TEXT of an
        unfinished / minutes-old permit, and 429 DAILY_CAP ``scope:
        key_ceiling`` (distinct persons a key follows up per 24 h; ``override``
        passes none of the last four). Every other key: STRICT, as above;
  * PATCH /contact-events/{id}          crm:contact  ``{state: sent | failed,
        chat_tg_id, msg_ids}`` after the send (``{id}`` = ``contact_event_id``);
  * POST  /unlogged-outbound/{chat_tg_id}/{msg_id}/mine  crm:founder of a key of
        no agent: the owner marks an
        ``unlogged_outbound`` item of ``/debts`` as typed by hand (origin
        ``owner``, the row closed); unmarked it stays origin ``unknown`` and
        the F8 metrics never credit it to the founder.

A person who wrote last gets an answer at any hour (purpose reply,
service or payment_reminder, ≤ 2 parts – 3 in soft mode); an initiative goes only 10:00–18:00
Europe/Moscow, ONE follow-up after our answer to a silent person (and one per
person a week through «ок»-loops), never to a person who never wrote. The
checks run in ``crm_reserve_contact`` under the per-person lock: two
parallel reservations serialise there and the second one sees the first one's
permit. The archive facts (last inbound, our
archived messages, coverage) come from the card read just before; the permits,
DNC, status and payments are read under the lock.

Texts never reach the API: ``text_sha256`` = sha256 of the NFC-normalised,
trimmed, whitespace-collapsed text (``text_sha256``, the same function the DM
archive reconciliation uses). Every POST / PATCH needs ``Idempotency-Key`` (as
in F3): a replay answers the stored response; refusals are not stored.

NOT a consumer of access or payments (crm/check.sh). Sends nothing.
"""

from __future__ import annotations

import hashlib
import logging
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictFloat, StrictInt, field_validator

from app import crm_api, crm_write, db
from app.crm_http import _NO_STORE
from app.crm_keys import SCOPE_CONTACT, SCOPE_FOUNDER, CrmKey, require_key
from app.crm_write import _Strict, _clean, _invalid
from app.config import settings
from app.errors import AppError

logger = logging.getLogger(__name__)

_TG_MAX = 1 << 53
_SHA = r"^[0-9a-f]{64}$"

Channel = Literal["founder_dm", "crm_bot", "email", "call", "other"]
Purpose = Literal["reply", "followup", "first_touch", "payment_reminder", "service",
                  "client_care"]
_TG_CHANNELS = ("founder_dm", "crm_bot")
ContactMode = Literal["soft", "strict"]


def contact_mode(key: CrmKey) -> ContactMode:
    """The one decision soft | strict of the outbound anti-spam.

    Soft only for a key holding ``crm:founder``, never an agent's key
    (``crm_keys`` strips the scope from a key the registry knows as an
    agent's; ``crm_contact_mode`` in the DB re-checks the key name, fail
    closed). Soft turns the pacing rules into warnings; an agent stays strict.

    Args:
        key: the resolved key of the request.

    Returns:
        ``"soft"`` for the human-supervised founder-DM operator, else ``"strict"``.
    """
    return "soft" if SCOPE_FOUNDER in key.scopes else "strict"


def contacts_enabled() -> bool:
    return bool(settings.crm_api and settings.crm_write and settings.crm_contacts)


def _require_enabled() -> None:
    if not contacts_enabled():
        raise AppError(404, "NOT_FOUND", "not found", headers=_NO_STORE)


router = APIRouter(prefix="/crm/v1", tags=["crm"], route_class=crm_write._WriteRoute,
                   dependencies=[Depends(_require_enabled)])


async def _contact_key(request: Request,
                       authorization: str = Header("", alias="Authorization")) -> CrmKey:
    return await require_key(request, authorization, SCOPE_CONTACT)


def text_sha256(text: str) -> str:
    """sha256 hex of the normalised text: NFC, trimmed, whitespace collapsed –
    the hash an agent (MCP ``log_contact``) and the DM archive both compute."""
    norm = " ".join(unicodedata.normalize("NFC", text.replace("\x00", " ")).split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def owner_ref_canonical(raw: str) -> str:
    """The one form of a client_care ``owner_ref`` before hashing: NFKC,
    invisible format characters (zero-width space / joiners, BOM) dropped,
    whitespace collapsed, case folded – so ``"MSG-1"`` and ``" msg-1\u200b"`` are
    one reference. Empty → the value had no visible character (refused).

    Args:
        raw: the reference as the agent sent it.

    Returns:
        The canonical reference (the recommended one: the owner's message id).
    """
    norm = unicodedata.normalize("NFKC", raw)
    norm = "".join(ch for ch in norm if unicodedata.category(ch) != "Cf")
    return " ".join(norm.split()).casefold()


def _now() -> datetime:
    """The anti-spam clock (the window, the TTL); a seam for the tests."""
    return datetime.now(timezone.utc)


class TurnMedia(_Strict):
    """The declared media of part 2 of a 2-part turn (a voice message).
    Only its kind counts for the claim; the duration and the file hash are kept
    for the audit."""

    part: Literal[2]
    kind: Literal["voice"]
    # Any positive number of seconds (an ogg duration is fractional: 41.3),
    # stored as whole seconds, half up, at least 1.
    duration_s: StrictInt | StrictFloat | None = Field(default=None, gt=0, le=3600,
                                                      allow_inf_nan=False)
    asset_sha256: str | None = Field(default=None, pattern=_SHA)

    @field_validator("duration_s")
    @classmethod
    def _whole_seconds(cls, value: int | float | None) -> int | None:
        return None if value is None else max(1, int(value + 0.5))


class ContactEventRequest(_Strict):
    direction: Literal["outbound", "inbound"] = "outbound"
    channel: Channel
    purpose: Purpose | None = None
    text_sha256: str | None = Field(default=None, pattern=_SHA)
    # ≤ 2: a strict key (every agent's); SoftContactEventRequest allows 3.
    parts: int = Field(default=1, ge=1, le=2)
    # what part 2 of a 2-part founder_dm turn is (exactly one entry); a
    # request without it is today's (any message of ours within 2 minutes).
    media: list[TurnMedia] | None = Field(default=None, min_length=1, max_length=1)
    draft_note: str | None = Field(default=None, max_length=400)
    # The chat of seen_inbound_msg_id / seen_last_msg_id (one of the person's).
    chat_tg_id: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    seen_inbound_msg_id: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    seen_last_msg_id: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    ref: str | None = Field(default=None, min_length=1, max_length=128)
    # The owner's message that ordered the client_care sends (its id or
    # link); only its sha256 reaches the DB.
    owner_ref: str | None = Field(default=None, min_length=1, max_length=128)
    override: bool = False
    override_reason: str | None = Field(default=None, max_length=600)

    @field_validator("draft_note")
    @classmethod
    def _note(cls, value: str | None) -> str | None:
        return _clean(value, 200)

    @field_validator("override_reason")
    @classmethod
    def _reason(cls, value: str | None) -> str | None:
        return _clean(value, 300)


class SoftContactEventRequest(ContactEventRequest):
    """The request of a soft-mode key: up to 3 parts of one turn. Chosen
    BEFORE parsing (``_request_model``), so a strict key's validation answer
    stays the base one byte for byte, every field error included."""

    parts: int = Field(default=1, ge=1, le=3)


def _request_model(key: CrmKey) -> type[ContactEventRequest]:
    """The request model of the key's mode."""
    return SoftContactEventRequest if contact_mode(key) == "soft" else ContactEventRequest


def _check_shape(req: ContactEventRequest, key: CrmKey) -> None:
    """Field rules per direction (400 VALIDATION_ERROR, ``loc`` only)."""
    soft = contact_mode(key) == "soft"
    if req.direction == "inbound":
        if req.channel in _TG_CHANNELS:
            # The DM archive is the inbound of Telegram: never self-reported.
            raise _invalid("channel", "inbound_has_archive")
        if req.ref is None:
            raise _invalid("ref", "missing")
        for name in ("purpose", "text_sha256", "chat_tg_id", "seen_inbound_msg_id",
                     "seen_last_msg_id", "override_reason", "draft_note", "owner_ref",
                     "media"):
            if getattr(req, name) is not None:
                raise _invalid(name, "not_with_inbound")
        if req.override:
            raise _invalid("override", "not_with_inbound")
        return
    if req.purpose is None:
        raise _invalid("purpose", "missing")
    if req.text_sha256 is None:
        raise _invalid("text_sha256", "missing")
    if req.ref is not None:
        raise _invalid("ref", "not_with_outbound")
    if req.purpose == "client_care":
        if req.owner_ref is None or not owner_ref_canonical(req.owner_ref):
            raise _invalid("owner_ref", "missing")
        if req.override:
            raise _invalid("override", "not_with_client_care")
    elif req.owner_ref is not None:
        raise _invalid("owner_ref", "not_with_purpose")
    if req.media is not None:
        # the archive claims a declared voice only in the founder's DM.
        if req.parts != 2:
            raise _invalid("media", "needs_parts_2")
        if req.channel != "founder_dm":
            raise _invalid("media", "not_with_channel")
        if req.purpose == "client_care":
            raise _invalid("media", "not_with_purpose")
    if (req.seen_inbound_msg_id or req.seen_last_msg_id) and req.chat_tg_id is None:
        raise _invalid("chat_tg_id", "missing")
    if req.chat_tg_id is not None and req.channel != "founder_dm":
        raise _invalid("chat_tg_id", "not_with_channel")
    if soft and req.chat_tg_id is not None and req.seen_last_msg_id is None:
        # STALE_VIEW guards a soft key only when it states its
        # view of the chat it names; without it a second answer to one inbound
        # looks like the accepted «one more a minute later». Strict: unchanged.
        raise _invalid("seen_last_msg_id", "missing")
    if req.override:
        if SCOPE_FOUNDER not in key.scopes:
            raise AppError(403, "FORBIDDEN_SCOPE", f"override needs {SCOPE_FOUNDER}")
        if req.override_reason is None:
            raise _invalid("override_reason", "missing")
    elif req.override_reason is not None and not soft:
        # Soft: the reason a warned rule was overridden, stored and echoed.
        raise _invalid("override_reason", "not_without_override")


def _msg(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    return rows[0] if rows else None


@dataclass(frozen=True)
class _Inbound:
    """What the server knows of the person's Telegram messages, as evidence."""

    last_at: str | None  # the latest one
    owes: bool  # it is not answered
    known: bool  # the archive holds the whole dialogue


def _inbound_evidence(rd: crm_api.ReplyDebt) -> _Inbound:
    """The card's reply debt as the facts of a permit."""
    # A reply_unknown (no archived proof of the stamped inbound) is not known:
    # an initiative needs the agent's evidence.
    return _Inbound(rd.last_inbound_at, rd.owes_reply,
                    rd.coverage == "known" and not rd.reply_unknown)


async def _latest_inbound_facts(
        tgs: list[int], last_inbound_at: str | None) -> tuple[bool | None, bool]:
    """The AI's needs_reply on the person's LATEST message, bound to that very
    message (by msg_id or an unambiguous time – ``crm_api.
    bound_verdict``, the same rule as /debts): False = a «closing» ack («спасибо»,
    «ок»), True = an answer is needed, None = no verdict bound to it. Unbound,
    stale or ambiguous never refuses a reply – and never counts as a
    message that needs an answer either (the follow-up cooldown).
    Also return whether the archive holds a message authored by the person."""
    inbound = crm_api._ts(last_inbound_at)
    if inbound is None or not tgs:
        return None, False
    rows, tail = await db.crm_gather(
        crm_api._read("applications", db.crm_reply_flags(tgs)),
        crm_api._read("dm", db.crm_dm_messages(tgs, limit=crm_api._SAME_SECOND, author="lead")))
    return crm_api.bound_verdict(rows, inbound, tail), bool(tail)


async def _facts(card: crm_api.PersonCard, req: ContactEventRequest) -> dict[str, Any]:
    """The facts for ``crm_reserve_contact``: the card's reply
    debt and chats (the RPC reads our turns from the archive itself, in its
    msg_id order) + the agent's evidence of a newer inbound / its view of the
    chat. Lead care also gets proof from the lead-authored DM archive rows."""
    rd = card.reply_debt
    tgs = card.tg_ids
    archive_max, stale = None, None
    if req.chat_tg_id is not None:
        if req.chat_tg_id not in tgs:
            raise AppError(422, "CONTACT_NOT_OF_PERSON", "this chat is not one of the person's")
        if req.seen_inbound_msg_id is not None:
            # The RPC accepts the evidence only above this AND above our own
            # turns' msg_ids (a repeated id never reopens a reply).
            last = _msg(await crm_api._read("dm", db.crm_dm_messages(
                [req.chat_tg_id], limit=1)))
            archive_max = int(last.get("msg_id") or 0) if last else None
        if req.seen_last_msg_id is not None:
            ours = _msg(await crm_api._read("dm", db.crm_dm_messages(
                [req.chat_tg_id], limit=1, author="founder")))
            if ours is not None and int(ours.get("msg_id") or 0) > req.seen_last_msg_id:
                stale = {"chat_tg_id": req.chat_tg_id, "msg_id": int(ours["msg_id"])}
    # A «closing» ack (the watcher read it and needs no answer) is no debt – but
    # only a flag bound to the latest inbound (never a stale one); after it every
    # turn of ours is a follow-up.
    inbound = _inbound_evidence(rd)
    verdict, has_archived_lead_message = await _latest_inbound_facts(
        tgs, inbound.last_at)
    facts: dict[str, Any] = {
        "tg_last_inbound_at": inbound.last_at,
        "tg_owes": inbound.owes and verdict is not False, "tg_ack": verdict is False,
        "tg_needs_reply": verdict is True,
        "coverage": "known" if inbound.known else "unknown",
        "opted_out": bool((card.bot or {}).get("opted_out")),
        "evidence_archive_max": archive_max, "last_outbound_at": rd.last_outbound_at,
        "stale": stale, "tg_ids": tgs, "status": card.status.value,
    }
    if req.purpose == "client_care":
        facts["tg_has_archived_lead_message"] = has_archived_lead_message
    return facts


def _sha_of_ref(raw: str | None) -> str:
    """sha256 hex of a stripped reference (``ref``, ``owner_ref``): the raw
    value never reaches the DB, the journal or the logs."""
    return hashlib.sha256((raw or "").strip().encode("utf-8")).hexdigest()


def _render(request: Request, out: Any, rid: str) -> JSONResponse:
    """``crm_write._render`` + ``Retry-After`` on 429 DAILY_CAP | CLIENT_CARE_CAP."""
    if isinstance(out, dict) and out.get("error") in ("DAILY_CAP", "CLIENT_CARE_CAP"):
        details = out.get("details") if isinstance(out.get("details"), dict) else {}
        retry = int(details.get("retry_after_s") or 60)
        code = str(out["error"])
        raise AppError(429, code, str(out.get("message") or code), details,
                       headers={**_NO_STORE, "X-Request-Id": rid, "Retry-After": str(retry)})
    return crm_write._render(request, out, rid)


@router.post("/persons/{person_id}/contact-events")
async def add_contact_event(person_id: str, request: Request,
                            key: CrmKey = Depends(_contact_key),
                            idempotency_key: str = Header("", alias="Idempotency-Key"),
                            x_request_id: str = Header("", alias="X-Request-Id")
                            ) -> JSONResponse:
    """Reserve an outbound contact through the anti-spam, or log an
    inbound e-mail / call. A refusal means: do not send.

    409 INBOUND_UNKNOWN: incomplete archive and no seen_inbound_msg_id supplied.
    409 INBOUND_NOT_NEW: seen_inbound_msg_id was supplied, but does not prove a
    new unanswered inbound newer than the archive and all our counted turns.
    Re-read the chat; reusing that inbound cannot reopen a reply. These refusals
    also apply to an initiative when incomplete coverage cannot justify it.

    For client_care, owner_ref is required. A buyer or a person who previously
    wrote can receive the owner's service messages at any hour. The same owner's
    order can cover several messages. Finish each permit before reserving the
    next. Duplicate text and the person's client_care cap still apply, as does DNC.
    For a non-buyer, 409 NEVER_WROTE means known coverage without an inbound.
    409 INBOUND_UNKNOWN means incomplete coverage without an archived
    lead-authored message, valid Telegram evidence or a logged inbound on any
    channel. An archived lead-authored message counts even when no reply is owed.
    The window, follow-up rules and the key's daily follow-up cap do not apply
    to client_care. It consumes no slot from the key's follow-up cap.

    Soft mode (a crm:founder key, never an agent's; ``policy.mode``): TOO_SOON,
    FOLLOWUP_LIMIT, OUTSIDE_WINDOW, DAILY_CAP, INBOUND_UNKNOWN (only when an
    inbound of the person is known) and PERSON_POSTPONED do not refuse: 201
    with send_allowed true, warnings [{code, message, details?,
    next_allowed_at?}], overridden_rules and the optional override_reason;
    parts up to 3. Still refused: CONTACT_BLOCKED, NEVER_WROTE, PERSON_CLOSED,
    PERSON_BOUGHT_NO_OUTREACH, CLIENT_CARE_*, STALE_VIEW, INBOUND_NOT_NEW,
    DUPLICATE_TEXT of an unfinished / minutes-old permit, 429 DAILY_CAP scope
    key_ceiling.
    """
    rid = crm_write._request_id(request, x_request_id)
    pid = crm_write._uuid(person_id, "person_id")
    idem = crm_write._idem_key(idempotency_key)
    req, data = await crm_write._parse(request, _request_model(key))
    _check_shape(req, key)
    actor_kind = "founder" if req.override else "agent"
    ctx = crm_write._ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                             actor_tg=None, rid=rid)
    # A replay answers what was granted then, whatever the clock says now.
    if (replay := await crm_write._replay(request, ctx, rid)) is not None:
        return replay
    ctx["now"] = _now().isoformat()
    if req.direction == "inbound":
        ref = _sha_of_ref(req.ref)
        out = await crm_write._rpc("crm_log_inbound", {
            "p_person": pid, "p_req": {"channel": req.channel, "ref_sha256": ref},
            "p_ctx": ctx})
        return _render(request, out, rid)
    card = await crm_api.build_card(pid, accompaniment=False)
    facts = await _facts(card, req)
    evidence = ({"chat_tg_id": req.chat_tg_id, "msg_id": req.seen_inbound_msg_id}
                if req.seen_inbound_msg_id is not None else None)
    p_req: dict[str, Any] = {"channel": req.channel, "purpose": req.purpose,
                             "text_sha256": req.text_sha256, "parts": req.parts,
                             "note": req.draft_note, "override": req.override,
                             "override_reason": req.override_reason, "evidence": evidence}
    if contact_mode(key) == "soft":
        # absent for a strict key (today's p_req, unchanged).
        p_req["mode"] = "soft"
    if req.media is not None:
        # absent for a request without media (today's p_req, unchanged).
        p_req["media"] = [m.model_dump(exclude_none=True) for m in req.media]
    if req.purpose == "client_care":
        # only the hash of the canonical form; the key is absent for
        # every other purpose.
        p_req["owner_ref_sha256"] = _sha_of_ref(owner_ref_canonical(req.owner_ref or ""))
    out = await crm_write._rpc("crm_reserve_contact", {
        "p_person": card.person_id, "p_req": p_req, "p_facts": facts, "p_ctx": ctx})
    return _render(request, out, rid)


class FinishContactRequest(_Strict):
    state: Literal["sent", "failed"]
    chat_tg_id: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    # ≤ 2: a strict key; SoftFinishContactRequest allows 3.
    msg_ids: list[int] = Field(default_factory=list, max_length=2)

    @field_validator("msg_ids")
    @classmethod
    def _ids(cls, value: list[int]) -> list[int]:
        if any(not 0 < m < _TG_MAX for m in value):
            raise ValueError("a msg_id out of range")
        return value


class SoftFinishContactRequest(FinishContactRequest):
    """PATCH of a soft-mode key: a 3-part permit's three ids; the DB caps
    them at the permit's parts. Chosen before parsing, as for the reservation."""

    msg_ids: list[int] = Field(default_factory=list, max_length=3)


async def _archived_sha(req: FinishContactRequest) -> dict[str, str]:
    """``{msg_id: text_sha256}`` of the claimed messages already archived with a
    text (the RPC refuses ONE claimed message whose text is not the reserved
    one). Not archived yet → absent: the reconciliation checks it later. The
    media kind of part 2 is not sent: the SQL reads the stored row."""
    if req.state != "sent" or req.chat_tg_id is None or not req.msg_ids:
        return {}
    rows = await crm_api._read("dm", db.crm_dm_messages(
        [req.chat_tg_id], limit=len(req.msg_ids), author="founder", msg_ids=req.msg_ids))
    return {str(r["msg_id"]): text_sha256(str(r["text"])) for r in rows
            if r.get("msg_id") is not None and r.get("text")}


@router.patch("/contact-events/{event_id}")
async def finish_contact_event(event_id: int, request: Request,
                               key: CrmKey = Depends(_contact_key),
                               idempotency_key: str = Header("", alias="Idempotency-Key"),
                               x_request_id: str = Header("", alias="X-Request-Id")
                               ) -> JSONResponse:
    """The result of the send: sent (with the chat and message ids when known –
    the archive then confirms it at once) or failed (the reservation stops
    counting). 404 CONTACT_EVENT_NOT_FOUND, 409 CONTACT_EVENT_CLOSED."""
    rid = crm_write._request_id(request, x_request_id)
    idem = crm_write._idem_key(idempotency_key)
    if not 0 < event_id < _TG_MAX:
        raise _invalid("event_id", "value_error", "path")
    req, data = await crm_write._parse(
        request, SoftFinishContactRequest if contact_mode(key) == "soft" else FinishContactRequest)
    ctx = crm_write._ctx(request, key, idem=idem, data=data, actor_kind="agent",
                             actor_tg=None, rid=rid)
    ctx["now"] = _now().isoformat()
    # Only the key that reserved finishes it (crm:founder: any).
    ctx["founder_scope"] = SCOPE_FOUNDER in key.scopes
    out = await crm_write._rpc("crm_finish_contact", {
        "p_event": event_id,
        "p_req": {"state": req.state, "chat_tg_id": req.chat_tg_id, "msg_ids": req.msg_ids,
                  "msg_sha256": await _archived_sha(req)},
        "p_ctx": ctx})
    return _render(request, out, rid)


async def reconcile_archived(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The DM archive batch just stored (``/crm/ingest/
    dm-messages``) against the permits by ``text_sha256`` – confirmed, or an
    ``unlogged_outbound`` debt. Best effort: a failure is logged (counts only,
    never a text) and the archive answer stands. None when off or failed."""
    if not contacts_enabled() or not rows:
        return None
    messages = [{"chat_tg_id": r["chat_tg_id"], "msg_id": r["msg_id"], "author": r["author"],
                 "sent_at": r["sent_at"],
                 "text_sha256": (text_sha256(str(r.get("text") or ""))
                                 if r.get("author") == "founder" and r.get("text") else None)}
                for r in rows]
    try:
        out = await db.crm_people_rpc("crm_reconcile", {
            "p_messages": messages, "p_ctx": {"now": _now().isoformat()}})
    except (db.DatabaseRequestError, httpx.HTTPError):
        logger.error("crm: dm reconcile failed (%d messages)", len(messages))
        return None
    if isinstance(out, dict):
        logger.info("crm: dm reconcile confirmed=%s unlogged=%s checked=%s",
                    out.get("confirmed"), out.get("unlogged"), out.get("checked"))
        return out
    return None


# ── the origin of an unlogged outbound ─────────────────────


async def _founder_key(request: Request,
                       authorization: str = Header("", alias="Authorization")) -> CrmKey:
    # crm:founder of a key of nobody: an agent key never holds it (
    # app.crm_keys.resolve; refuses an agent actor again).
    return await require_key(request, authorization, SCOPE_FOUNDER)


@router.post("/unlogged-outbound/{chat_tg_id}/{msg_id}/mine")
async def mark_unlogged_mine(chat_tg_id: int, msg_id: int, request: Request,
                             key: CrmKey = Depends(_founder_key),
                             x_request_id: str = Header("", alias="X-Request-Id")
                             ) -> JSONResponse:
    """The owner marks an ``unlogged_outbound`` item of ``/debts`` (our archived
    DM message no permit claims: its ``chat_tg_id`` + ``msg_id``) as typed by
    hand: origin ``owner``, the row is closed, the F8 metrics credit it to the
    founder (unmarked: ``unknown``).
    Repeat: ``changed: false``. 404 UNLOGGED_NOT_FOUND, 409 UNLOGGED_CLAIMED (a
    permit claimed it: an agent's logged send). No Idempotency-Key: the mark is
    a state, a repeat changes nothing."""
    rid = crm_write._request_id(request, x_request_id)
    for name, value in (("chat_tg_id", chat_tg_id), ("msg_id", msg_id)):
        if not 0 < value < _TG_MAX:
            raise _invalid(name, "value_error", "path")
    out = await crm_write._rpc("crm_unlogged_mark_mine", {
        "p_chat": chat_tg_id, "p_msg": msg_id, "p_ctx": {"actor": key.name}})
    return crm_write._render(request, out, rid)


# The CRM OpenAPI document (``crm_api.crm_openapi``): the JSON bodies and
# the key scope of the contact routes, by endpoint name.
OPENAPI_OPS: dict[str, tuple[type[BaseModel] | None, str]] = {
    "add_contact_event": (ContactEventRequest, SCOPE_CONTACT),
    "finish_contact_event": (FinishContactRequest, SCOPE_CONTACT),
    "mark_unlogged_mine": (None, SCOPE_FOUNDER),
}
