"""Intake from the DM watcher: dialog stages and AI notes.

  * POST /crm/ingest/dm-events  ``agent:dm-events:write``  who wrote last, when
  * POST /crm/ingest/notes      ``agent:notes:write``      the AI's note, temperature
        and suggestions on the applications of a Telegram id

The rules live here and in the ``crm_*`` RPCs, never in the watcher: a stage is
stamped once, a refusal closes only an open lead that did not buy, and a new
message of a person returns them to work.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app import db
from app.config import settings
from app.crm_http import client_ip, rate_limited, require_scope
from app.crm_keys import SCOPE_DM_EVENTS_WRITE, SCOPE_NOTES_WRITE
from app.errors import AppError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/crm/ingest", tags=["ingest"])

_LeadStatus = Literal["declined", "no_response", "postponed"]
_LeadStatusReason = Literal["price", "not_now", "wrong_product", "installments",
                            "no_business", "other"]
_LEAD_STATUS_NOTE_MAX = 300


# ── DM watcher + AI notes ────────────────────────────────────────────────

_MAX_ITEMS = 200
_DM_WATCH = "dm-watch"
_NOTE_MAX = 600


def _utc_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


class WebinarWroteAfter(BaseModel):
    registered_at: AwareDatetime
    first_lead_msg_at: AwareDatetime


class CrmDmEvent(BaseModel):
    tg_id: int = Field(gt=0, lt=1 << 53)
    last_dm_at: AwareDatetime
    # Earliest DM message the watcher saw (stamps dm_contacted_at); falls back to
    # last_dm_at when absent.
    first_dm_at: AwareDatetime | None = None
    # The founder's message with the terms/prices (stamps terms_sent_at); falls back
    # to last_dm_at when absent.
    terms_sent_at: AwareDatetime | None = None
    founder_replied: bool = False
    terms_sent: bool = False
    # The lead wrote at least one message in the DM (default: the event itself
    # means there is a conversation the lead started).
    lead_wrote: bool = True
    # Dialog state, written only when the watcher sends ``last_sender``:
    # who wrote the newest message, the newest message of each side, and whether
    # the lead read the founder's newest message (null = unknown).
    last_sender: Literal["founder", "lead"] | None = None
    last_founder_msg_at: AwareDatetime | None = None
    last_lead_msg_at: AwareDatetime | None = None
    founder_msg_read: bool | None = None
    # the lead's FIRST message the watcher saw (above the floor it knows) —
    # stamps crm_registrations.dm_contacted_at; absent → last_lead_msg_at.
    first_lead_msg_at: AwareDatetime | None = None
    # per webinar registration time the registrant's
    # first own message at/after it — the exact stamp of that registration row.
    mk_wrote_after: list[WebinarWroteAfter] = Field(default_factory=list, max_length=50)


class CrmDmEventsRequest(BaseModel):
    items: list[CrmDmEvent] = Field(max_length=_MAX_ITEMS)


class CrmDmEventsResponse(BaseModel):
    ok: bool = True
    matched: int
    dm_contacted: int
    terms_sent: int
    last_dm: int
    # Applications whose dialog state changed.
    dialog: int = 0
    # webinar registrations newly stamped «wrote to the founder».
    webinar_dm: int = 0
    # tg_ids with neither a main-stream application nor a webinar registration.
    unknown_tg_ids: list[int] = Field(default_factory=list)


def _db_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _later(new: str, current: Any) -> bool:
    """``new`` (UTC ISO) is after ``current`` (DB timestamp or None)."""
    cur = _db_ts(current)
    return cur is None or datetime.fromisoformat(new) > cur


def _not_before(value: datetime | None, floor: datetime | None) -> bool:
    """``value`` is present and not earlier than the application's ``created_at``."""
    return value is not None and (floor is None or value >= floor)


def _same_ts(a: Any, b: Any) -> bool:
    return _db_ts(a) == _db_ts(b)


def _dialog_body(ev: "CrmDmEvent", floor: datetime | None) -> dict[str, Any]:
    """The dialog-state columns of one event; timestamps before the floor → null."""
    def ts(value: datetime | None) -> str | None:
        return _utc_iso(value) if _not_before(value, floor) else None

    return {"last_sender": ev.last_sender,
            "last_founder_msg_at": ts(ev.last_founder_msg_at),
            "last_lead_msg_at": ts(ev.last_lead_msg_at),
            "founder_msg_read": ev.founder_msg_read}


def _dialog_changed(body: dict[str, Any], row: dict[str, Any]) -> bool:
    for key, value in body.items():
        if key.endswith("_at"):
            if not _same_ts(value, row.get(key)):
                return True
        elif value != row.get(key):
            return True
    return False


def _apps_by_tg(rows: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        try:
            out.setdefault(int(r.get("tg_id")), []).append(r)
        except (TypeError, ValueError):
            continue
    return out


@router.post("/dm-events", response_model=CrmDmEventsResponse,
             dependencies=[Depends(require_scope(SCOPE_DM_EVENTS_WRITE))])
async def crm_dm_events(req: CrmDmEventsRequest,
                                 request: Request) -> CrmDmEventsResponse:
    """DM-watch stage events, matched to applications by tg_id. Bot-only, idempotent.

    Per matching application:
      * dm_contacted_at — first time only (CAS on null, dm_marked_by='dm-watch'),
        when the lead wrote or the founder replied;
      * terms_sent_at — first time only (CAS on null), when terms_sent;
      * last_dm_at — moves forward only.
    A repeat of the same batch writes nothing. tg_ids with no application are
    returned in ``unknown_tg_ids``. Time floor = the application's created_at: an
    event whose last_dm_at is older is ignored for that application (an old
    conversation about something else); an older first_dm_at falls back to last_dm_at and an
    older terms_sent_at does not stamp terms_sent.
    """
    if rate_limited(f"crmdm:{client_ip(request)}", 60):
        raise AppError(429, "RATE_LIMITED", "too many requests")
    # Last event per tg_id wins inside one batch (the watcher sends one per chat).
    events: dict[int, CrmDmEvent] = {e.tg_id: e for e in req.items}
    by_tg = _apps_by_tg(await db.crm_applications_by_tg_ids(list(events)))
    dm_new = terms_new = last_new = dialog_new = 0
    for tg_id, ev in events.items():
        last = _utc_iso(ev.last_dm_at)
        for app_row in by_tg.get(tg_id, []):
            aid = str(app_row.get("id"))
            floor = _db_ts(app_row.get("created_at"))
            if not _not_before(ev.last_dm_at, floor):
                continue
            if (ev.lead_wrote or ev.founder_replied) and not app_row.get("dm_contacted_at"):
                first = ev.first_dm_at if _not_before(ev.first_dm_at, floor) else None
                at = _utc_iso(first or ev.last_dm_at)
                if await db.patch_crm_application(
                        application_id=aid,
                        body={"dm_contacted_at": at, "dm_marked_by": _DM_WATCH},
                        guard={"dm_contacted_at": "is.null"}):
                    dm_new += 1
            terms_ok = ev.terms_sent_at is None or _not_before(ev.terms_sent_at, floor)
            if ev.terms_sent and terms_ok and not app_row.get("terms_sent_at"):
                at = _utc_iso(ev.terms_sent_at or ev.last_dm_at)
                if await db.patch_crm_application(
                        application_id=aid, body={"terms_sent_at": at},
                        guard={"terms_sent_at": "is.null"}):
                    terms_new += 1
            if _later(last, app_row.get("last_dm_at")):
                guard = ({"last_dm_at": "is.null"} if not app_row.get("last_dm_at")
                         else {"last_dm_at": f"lt.{last}"})
                if await db.patch_crm_application(
                        application_id=aid, body={"last_dm_at": last}, guard=guard):
                    last_new += 1
            # Dialog state: the newest snapshot wins (an older event never rolls it
            # back); a repeat of the same state writes nothing.
            stored = _db_ts(app_row.get("last_dm_at"))
            if ev.last_sender is not None and (stored is None or ev.last_dm_at >= stored):
                body = _dialog_body(ev, floor)
                if _dialog_changed(body, app_row) and await db.patch_crm_application(
                        application_id=aid, body=body):
                    dialog_new += 1
    mk_rows = await db.webinar_rows_by_tg_ids(list(events))
    mk_new = await _stamp_webinar_dm(events, mk_rows)
    mk_tgs = {t for r in mk_rows if (t := _int_or_none(r.get("tg_id")))}
    unknown = sorted(t for t in events if t not in by_tg and t not in mk_tgs)
    return CrmDmEventsResponse(
        matched=len(events) - len(unknown), dm_contacted=dm_new, terms_sent=terms_new,
        last_dm=last_new, dialog=dialog_new, webinar_dm=mk_new, unknown_tg_ids=unknown)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def webinar_dm_at(ev: CrmDmEvent, floor: datetime | None) -> datetime | None:
    """When the registrant first wrote to the founder after ``floor`` (their
    registration), or None. Only the LEAD's own messages count: a chat where only
    the founder wrote, or where the lead's newest message predates the
    registration, is not «wrote».

    Exact: the watcher's ``mk_wrote_after`` entry for this very registration time
    (sent whenever it knows the registrations). Fallback without ``mk_wrote_after``: the
    first lead message above the floor, else the newest one."""
    if floor is None:
        return None
    if ev.mk_wrote_after:  # exact, independent of the CRM window's ``lead_wrote``
        exact = [w.first_lead_msg_at for w in ev.mk_wrote_after
                 if w.registered_at == floor and _not_before(w.first_lead_msg_at, floor)]
        return min(exact) if exact else None
    if not ev.lead_wrote or not _not_before(ev.last_lead_msg_at, floor):
        return None
    if _not_before(ev.first_lead_msg_at, floor):
        return ev.first_lead_msg_at
    return ev.last_lead_msg_at


async def _stamp_webinar_dm(events: dict[int, CrmDmEvent],
                                rows: list[dict[str, Any]]) -> int:
    """first-stamp dm_contacted_at on every matching registration (CAS on null)."""
    stamped = 0
    for r in rows:
        ev = events.get(_int_or_none(r.get("tg_id")) or 0)
        if ev is None or r.get("dm_contacted_at"):
            continue
        at = webinar_dm_at(ev, _db_ts(r.get("created_at")))
        if at is not None and await db.stamp_webinar_dm(
                registration_id=str(r.get("id")), at=_utc_iso(at)):
            stamped += 1
    return stamped

class CrmNote(BaseModel):
    tg_id: int = Field(gt=0, lt=1 << 53)
    note: str = Field(min_length=1, max_length=2000)
    temp: Literal["hot", "warm", "cold"]
    # the lead clearly refused / asked not to write (None = not reported,
    # the stored flag is left as is).
    declined: bool | None = None
    # the lead's LAST message needs the founder's answer (False = a closing
    # ack, «спасибо, буду иметь в виду»). None = not reported, stored value kept.
    needs_reply: bool | None = None
    # AI estimate — the lead promised in the DM to pay later (and by when, if
    # named). None = not reported, the stored value is kept.
    pay_later: bool | None = None
    pay_by: date | None = None
    # AI estimate — an invoice / payment requisites were sent in the DM, or
    # the lead asked for an invoice / sent their requisites (and when). None = not
    # reported, the stored value is kept.
    invoice_sent: bool | None = None
    invoice_sent_at: date | None = None
    # AI suggestion of a closed-lead status (+ reason). Absent = not
    # reported (kept); an explicit null clears the stored suggestion.
    # 'declined' (an explicit refusal) also CLOSES an open, not-bought lead
    # (see ``_auto_close_declined``); 'postponed' / 'no_response' stay suggestions
    # the founder confirms.
    suggest_status: _LeadStatus | None = None
    suggest_reason: _LeadStatusReason | None = None
    # the newest LEAD message the note is based on — the auto-close evidence
    # after a founder reopen. Optional: absent → the application's stored
    # last_lead_msg_at (written by /crm/ingest/dm-events, which the watcher posts before
    # /crm/ingest/notes in the same pass).
    last_lead_msg_at: AwareDatetime | None = None
    # CRM F4 (CRM_CONTACTS): the Telegram msg_id of that newest lead
    # message in the lead's chat – binds needs_reply to it exactly. Optional;
    # ignored with the flag off.
    last_lead_msg_id: int | None = Field(default=None, gt=0, lt=1 << 53)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, value: str) -> str:
        text = " ".join(value.replace("\x00", " ").split())
        if not text:
            raise ValueError("empty note")
        # Hard DB cap (check ≤ 600): trim rather than reject a slightly long note.
        return text[:_NOTE_MAX]


def _reopens(n: CrmNote) -> bool:
    """The note's newest lead message brings the person back: the AI says it
    needs an answer (``needs_reply`` true – a closing ack «спасибо», «ок» is
    false, and an unreported flag is no evidence), and it is no refusal."""
    return (n.needs_reply is True and n.declined is not True
            and n.suggest_status != "declined")


async def _auto_reopen(tg_id: int, rows: list[dict[str, Any]], n: CrmNote,
                       now: str) -> None:
    """CRM_WRITE: a new inbound message that is not closing
    returns the PERSON to work, founder decisions included:
    the CRM state → open with one ``status_changed`` event (actor_kind system)
    and every closed application of the person older than the message reopens.
    With applications on the tg: ``crm_inbound`` by them (evidence: the
    note's ``last_lead_msg_at``, else the stored one). Without (a registrant, an
    order-only person, another tg of someone): ``crm_inbound_tg`` by the tg's
    owner, only on the note's own ``last_lead_msg_at``. Either way the
    archive must hold the person's message at/after it. Best effort: a failure
    is logged, the notes answer stays as it was."""
    if not _reopens(n):
        return
    ctx = {"at": now, "founder_tg": settings.founder_tg_id}
    try:
        if not rows:
            if n.last_lead_msg_at is not None:
                await db.crm_people_rpc("crm_inbound_tg", {
                    "p_tg_ids": [tg_id], "p_msg_at": _utc_iso(n.last_lead_msg_at),
                    "p_ctx": ctx})
            return
        evidence = n.last_lead_msg_at or max(
            (t for r in rows if (t := _db_ts(r.get("last_lead_msg_at"))) is not None),
            default=None)
        if evidence is None:
            return
        await db.crm_people_rpc("crm_inbound", {
            "p_applications": sorted({str(r.get("id")) for r in rows}),
            "p_msg_at": _utc_iso(evidence), "p_ctx": ctx})
    except (db.DatabaseRequestError, httpx.HTTPError):
        logger.warning("crm: auto-reopen failed")


class CrmNotesRequest(BaseModel):
    items: list[CrmNote] = Field(max_length=_MAX_ITEMS)


class CrmNotesResponse(BaseModel):
    ok: bool = True
    updated: int
    # applications the AI closed as 'declined' in this batch.
    auto_closed: int = 0
    unknown_tg_ids: list[int] = Field(default_factory=list)


def _suggest_body(n: CrmNote) -> dict[str, Any]:
    """ai_status_* columns of one note: absent = kept, null = cleared.

    A reported status always rewrites the paired reason (absent reason → null), so
    a new suggestion never inherits a stale reason; a reason alone is written alone.
    """
    sent = n.model_fields_set
    if "suggest_status" in sent:
        return {"ai_status_suggest": n.suggest_status,
                "ai_status_reason": n.suggest_reason if n.suggest_status else None}
    if "suggest_reason" in sent:
        return {"ai_status_reason": n.suggest_reason}
    return {}


@router.post("/notes", response_model=CrmNotesResponse,
             dependencies=[Depends(require_scope(SCOPE_NOTES_WRITE))])
async def crm_notes(req: CrmNotesRequest,
                             request: Request) -> CrmNotesResponse:
    """Upsert the AI note + temperature on every application of each tg_id. Bot-only.

    a 'declined' suggestion also auto-closes the application when allowed
    (``_auto_close_declined``); the note itself is written either way.
    """
    if rate_limited(f"crmnotes:{client_ip(request)}", 60):
        raise AppError(429, "RATE_LIMITED", "too many requests")
    notes: dict[int, CrmNote] = {n.tg_id: n for n in req.items}
    by_tg = _apps_by_tg(await db.crm_applications_by_tg_ids(list(notes)))
    now = datetime.now(timezone.utc).isoformat()
    if settings.crm_api and settings.crm_write and settings.crm_contacts:
        # CRM F4: every bound verdict is kept per message (the application
        # keeps only the latest) – the anti-spam reads the past ones to tell an
        # answer from a follow-up. Before the applications: a failure is a 5xx the
        # watcher retries, never a verdict silently lost.
        verdicts = [{"tg_id": tg, "needs_reply": n.needs_reply,
                     "inbound_msg_id": n.last_lead_msg_id,
                     "inbound_at": (n.last_lead_msg_at.isoformat()
                                    if n.last_lead_msg_at is not None else None)}
                    for tg, n in notes.items()
                    if tg in by_tg and n.needs_reply is not None
                    and (n.last_lead_msg_id is not None or n.last_lead_msg_at is not None)]
        if verdicts:
            await db.crm_people_rpc("crm_note_verdicts", {"p_items": verdicts})
    updated = closed = 0
    for tg_id, n in notes.items():
        for app_row in by_tg.get(tg_id, []):
            body: dict[str, Any] = {"ai_note": n.note, "ai_temp": n.temp,
                                    "ai_updated_at": now}
            if n.declined is not None:
                body["ai_declined"] = n.declined
            if n.needs_reply is not None:
                body["ai_needs_reply"] = n.needs_reply
                if settings.crm_api and settings.crm_write and settings.crm_contacts:
                    # CRM F4: the inbound this verdict was evaluated on, ONLY
                    # as the note states it – no fallback to the stored stamp (a
                    # late note about an old «ок» would bind to a newer question).
                    # Absent → unbound: the verdict never refuses a reply.
                    body["ai_needs_reply_inbound_at"] = (
                        n.last_lead_msg_at.isoformat() if n.last_lead_msg_at is not None
                        else None)
                    body["ai_needs_reply_inbound_msg_id"] = n.last_lead_msg_id
            if n.pay_later is not None:
                body["ai_pay_later"] = n.pay_later
            if n.pay_by is not None:
                body["ai_pay_by"] = n.pay_by.isoformat()
            if n.invoice_sent is not None:
                body["ai_invoice_sent"] = n.invoice_sent
            if n.invoice_sent_at is not None:
                body["ai_invoice_sent_at"] = n.invoice_sent_at.isoformat()
            body.update(_suggest_body(n))
            if await db.patch_crm_application(
                    application_id=str(app_row.get("id")), body=body):
                updated += 1
                if await _auto_close_declined(app_row, n):
                    closed += 1
        if settings.crm_write:
            await _auto_reopen(tg_id, by_tg.get(tg_id, []), n, now)
    unknown = sorted(t for t in notes if t not in by_tg)
    return CrmNotesResponse(updated=updated, auto_closed=closed,
                                 unknown_tg_ids=unknown)

async def crm_status_write(aid: str, req: dict[str, Any], *, mode: str, actor: str,
                           actor_kind: str, at: str, actor_tg: int | None = None,
                           guard_reopened_at: Any = None,
                           evidence_at: str | None = None) -> bool:
    """CRM_WRITE (F3): THE status RPC ``crm_set_status`` writes
    the application exactly as the PATCH did (``mode`` legacy | ai; ai only while
    open and not reopened since ``guard_reopened_at``) plus the person's CRM state
    and one journal event per change, under the person lock (ai: only an open
    person, and after a reopen only on ``evidence_at`` newer than it). True when
    the application was written. A buyer (any order of the PERSON paid, partially
    paid or comp – checked in the RPC under the lock) is never closed: legacy →
    422 LEAD_PAID, ai → False."""
    out = await db.crm_people_rpc("crm_set_status", {
        "p_person": None, "p_application": aid, "p_req": req,
        "p_ctx": {"mode": mode, "actor": actor, "actor_kind": actor_kind, "at": at,
                  "actor_tg": actor_tg, "founder_tg": settings.founder_tg_id,
                  "guard_reopened_at": guard_reopened_at, "evidence_at": evidence_at}})
    if isinstance(out, dict) and out.get("paid") is True and mode == "legacy":
        raise AppError(422, "LEAD_PAID", "a paid lead cannot be closed")
    return isinstance(out, dict) and out.get("written") is True

_AI_NOTE_PREFIX = "ИИ: "


async def _auto_close_declined(app_row: dict[str, Any], n: CrmNote) -> bool:
    """close an OPEN lead as 'declined' on the AI's explicit-refusal verdict.

    Only when ALL hold (else nothing is written and the suggestion stays):
      * the note suggests 'declined' (postponed / no_response never close);
      * the lead has no status (a founder — or earlier AI — status is never
        overwritten);
      * after a founder reopen, the refusal is NEW: the newest lead message behind
        the note (``n.last_lead_msg_at``, else the stored ``last_lead_msg_at``) is
        after ``lead_status_reopened_at``; unknown evidence → no close;
      * the person has not bought: ``crm_set_status`` checks it under the person lock,
        with a compare-and-set on «still open + same reopen stamp», so a concurrent
        founder decision always wins. True when the lead was closed.
    """
    if (not settings.crm_write or n.suggest_status != "declined"
            or app_row.get("lead_status")):
        return False
    raw_reopened = app_row.get("lead_status_reopened_at")
    reopened = _db_ts(raw_reopened)
    if reopened is not None:
        evidence = n.last_lead_msg_at or _db_ts(app_row.get("last_lead_msg_at"))
        if evidence is None or evidence <= reopened:
            return False
    aid = str(app_row.get("id"))
    note = f"{_AI_NOTE_PREFIX}{n.note}"[:_LEAD_STATUS_NOTE_MAX].rstrip()
    seen = n.last_lead_msg_at or _db_ts(app_row.get("last_lead_msg_at"))
    return await crm_status_write(
        aid, {"status": "declined", "reason": n.suggest_reason or "other", "note": note},
        mode="ai", actor="ai:dm-watch", actor_kind="ai",
        at=datetime.now(timezone.utc).isoformat(),
        guard_reopened_at=raw_reopened or None,
        evidence_at=_utc_iso(seen) if seen else None)
