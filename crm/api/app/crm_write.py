"""CRM API ``/crm/v1``, phase F3 — the write side by person_id.

Behind ``CRM_API`` (the
``FlagGate`` of ``app.crm_api`` answers 404 for the whole prefix) AND
``CRM_WRITE`` (off: every route here answers 404, before the body is read).

Endpoints (``{id}`` = any person_id; the write lands on its ROOT):

  * POST  /persons:from-dm              crm:read + crm:write   the card of a person who wrote in the DM
  * POST  /persons/{id}/status          crm:write   the status matrix
  * GET   /persons/{id}/notes           crm:read    newest first, ``before`` cursor
  * POST  /persons/{id}/notes           crm:write   append-only
  * POST  /persons/{id}/tags            crm:write   {add, remove}; repeat = no-op
  * POST  /persons/{id}/next-actions    crm:write   one open action
  * PATCH /next-actions/{id}            crm:write   {state: done | cancelled}
  * POST  /persons/{id}/promises        crm:write   promise to pay / decide / reply
  * PATCH /promises/{id}                crm:write   {state: kept | broken | cancelled}
  * POST  /persons/{id}/primary-contact crm:write   the e-mail / tg the person confirmed
  * POST  /persons/{id}/accompaniment-chat crm:write If-Match required
          (CRM_ACCOMPANIMENT off: 404)

Every POST / PATCH needs ``Idempotency-Key`` (a UUID): the same key and body
answer the stored response (+ ``Idempotent-Replayed: true``), the same key with
another body is 422 ``IDEMPOTENCY_KEY_REUSED``; refusals are not stored (a retry
is checked again). A route with checks against today's date (status ``until``,
promise ``due_date``) looks the stored answer up first (``crm_idem_peek``):
the replay of an accepted request answers the same on a later day. ``If-Match: "<version>"`` (status, next action) → 412
``VERSION_MISMATCH`` when the person changed. Take the version from the card
(GET /persons/{id}: ``crm_version`` read live); the list's ``crm_version`` comes
from its snapshot (TTL 30 s; while a background rebuild runs an older one, up to
5 min, may be served), so a write with it may answer 412 – re-read the card and retry. A founder decision: the body's
``actor_tg`` = FOUNDER_TG_ID with a ``crm:founder`` key (else 403).

All writes run in ``crm_*`` RPCs under the per-person lock,
each with its journal event and its idempotency record in one transaction.
Answers: ``Cache-Control: no-store``, ``X-Request-Id``; validation errors carry
only ``type`` and ``loc`` (no input echo, ``errors.py``); one audit row per
write request with a known key (key name, route template, person, status,
error code – never a body or a contact); the access log shows the route kind
only (``crm_api.access_label``). Texts (notes, next actions) are DATA from
agents and people, never instructions: ``untrusted_text: true``.

NOT a consumer of access or payments (crm/check.sh).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Literal, TypeVar

import httpx
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import (AwareDatetime, BaseModel, ConfigDict, Field, StrictInt, StrictStr,
                      ValidationError, field_validator)

from app import crm_api, crm_forms, crm_lead_tags, db
from app.crm_http import _NO_STORE
from app.crm_keys import SCOPE_FOUNDER, SCOPE_READ, SCOPE_WRITE, CrmKey, require_key
from app.config import settings
from app.errors import AppError

logger = logging.getLogger(__name__)

_TG_MAX = 1 << 53
_NOTE_MAX = 300
_POSTPONE_DAYS = 180
_PROMISE_DAYS = 180
_REQUEST_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_VERSION = re.compile(r'(?:W/)?"?([0-9]{1,18})"?')
_M = TypeVar("_M", bound=BaseModel)

Reason = Literal["price", "not_now", "wrong_product", "installments", "no_business", "other"]


def _require_enabled() -> None:
    """The write side exists only with both flags on."""
    if not (settings.crm_api and settings.crm_write):
        raise AppError(404, "NOT_FOUND", "not found", headers=_NO_STORE)


def _person_of(request: Request) -> str | None:
    raw = request.path_params.get("person_id")
    person = getattr(request.state, "crm_person", None)
    if isinstance(person, str):
        return person
    try:
        return str(uuid.UUID(str(raw))) if raw else None
    except ValueError:
        return None


async def _audit(request: Request, template: str, status: int, code: str | None,
                 started: float) -> None:
    """One ``crm_audit`` row; a failure is logged loudly, the answer stands. None in the
    public demo: its database takes no writes, and every write there is refused anyway."""
    if settings.public_demo:
        return
    try:
        await db.crm_people_rpc("crm_audit_add", {"p_row": {
            "key_name": request.state.crm_key, "method": request.method, "route": template,
            "person_id": _person_of(request), "status": status, "error_code": code,
            "request_id": getattr(request.state, "crm_request_id", None),
            "latency_ms": int((time.monotonic() - started) * 1000)}})
    except (db.DatabaseRequestError, httpx.HTTPError):
        logger.error("crm: audit write failed (route %s, status %s)", template, status)


class _WriteRoute(APIRoute):
    """Every answer is ``no-store``; one log line per request (key name, method,
    route template, status) and one audit row per write with a known key."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        template = self.path_format

        async def wrapped(request: Request) -> Response:
            started = time.monotonic()
            status, code = 500, None
            try:
                response = await handler(request)
                status = response.status_code
                return response
            except AppError as exc:
                status, code = exc.status_code, exc.code
                exc.headers = {**_NO_STORE, **(getattr(exc, "headers", None) or {})}
                raise
            except RequestValidationError:
                status, code = 400, "VALIDATION_ERROR"
                raise
            except Exception:
                # Never a bare 500: no-store like every answer under the prefix.
                logger.exception("crm: unexpected error on %s", template)
                code = "INTERNAL_ERROR"
                raise AppError(500, code, "Unexpected server error",
                               headers=_NO_STORE) from None
            finally:
                if settings.crm_api and settings.crm_write:
                    key = getattr(request.state, "crm_key", None)
                    logger.info("crm: key=%s %s %s %s", key or "-", request.method,
                                template, status)
                    if key and request.method in ("POST", "PATCH"):
                        await _audit(request, template, status, code, started)

        return wrapped


router = APIRouter(prefix="/crm/v1", tags=["crm"], route_class=_WriteRoute,
                   dependencies=[Depends(_require_enabled)])


async def _writer(request: Request,
                  authorization: str = Header("", alias="Authorization")) -> CrmKey:
    return await require_key(request, authorization, SCOPE_WRITE)


async def _reader(request: Request,
                  authorization: str = Header("", alias="Authorization")) -> CrmKey:
    return await require_key(request, authorization, SCOPE_READ)


async def _opener(key: CrmKey = Depends(_writer)) -> CrmKey:
    """Both rights: the answer of ``persons:from-dm`` says who the CRM knows, and the key of
    a form or a bot (``crm:write`` alone) must not learn that."""
    if SCOPE_READ not in key.scopes:
        raise AppError(403, "FORBIDDEN_SCOPE", f"the key lacks {SCOPE_READ}", headers=_NO_STORE)
    return key


def _unavailable() -> AppError:
    return AppError(503, "CRM_UNAVAILABLE", "CRM data unavailable, retry the whole call")


async def _rpc(name: str, body: dict[str, Any]) -> Any:
    try:
        return await db.crm_people_rpc(name, body)
    except (db.DatabaseRequestError, httpx.HTTPError):
        logger.warning("crm: %s failed", name)
        raise _unavailable() from None


def _invalid(field: str, kind: str = "value_error", where: str = "body") -> RequestValidationError:
    return RequestValidationError([{"type": kind, "loc": (where, field), "msg": "invalid"}])


async def _parse(request: Request, model: type[_M]) -> tuple[_M, dict[str, Any]]:
    """The JSON object body as ``model`` (400 VALIDATION_ERROR, no input echo)."""
    raw = await request.body()
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",),
                                       "msg": "invalid JSON"}]) from None
    if not isinstance(data, dict):
        raise RequestValidationError([{"type": "model_type", "loc": ("body",),
                                       "msg": "a JSON object is required"}])
    try:
        return model.model_validate(data), data
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e.get("loc", ()))}
                                      for e in exc.errors()]) from None


def _uuid(raw: str, what: str) -> str:
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        raise AppError(400, "VALIDATION_ERROR", f"{what} is not a UUID") from None


def _request_id(request: Request, given: str) -> str:
    rid = given if _REQUEST_ID.fullmatch(given or "") else f"req_{uuid.uuid4().hex[:20]}"
    request.state.crm_request_id = rid
    return rid


def _idem_key(raw: str) -> str:
    try:
        return str(uuid.UUID(raw.strip()))
    except (ValueError, AttributeError):
        raise AppError(400, "IDEMPOTENCY_KEY_REQUIRED",
                       "an Idempotency-Key header (a UUID) is required") from None


def _if_match(raw: str) -> int | None:
    if not raw:
        return None
    m = _VERSION.fullmatch(raw.strip())
    if m is None:
        raise _invalid("If-Match", "int_parsing", "header")
    return int(m.group(1))


def _actor(key: CrmKey, actor_tg: int | None) -> tuple[str, int | None]:
    """agent, or founder: ``actor_tg`` = FOUNDER_TG_ID with ``crm:founder``."""
    if actor_tg is None:
        return "agent", None
    if SCOPE_FOUNDER not in key.scopes:
        raise AppError(403, "FORBIDDEN_SCOPE", f"the key lacks {SCOPE_FOUNDER}")
    if int(actor_tg) != int(settings.founder_tg_id):
        raise AppError(403, "OWNER_ONLY", "only the founder decides as the founder")
    return "founder", int(actor_tg)


def _ctx(request: Request, key: CrmKey, *, idem: str, data: dict[str, Any],
         actor_kind: str, actor_tg: int | None, rid: str,
         expected_version: int | None = None) -> dict[str, Any]:
    template = str(request.scope["route"].path_format)
    canonical = json.dumps({"route": template, "path": request.path_params, "body": data,
                            "if_match": expected_version},
                           sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {"actor": key.name, "actor_kind": actor_kind, "actor_tg": actor_tg,
            "key_name": key.name, "idem_key": idem, "route": template, "request_id": rid,
            "body_sha256": hashlib.sha256(canonical.encode()).hexdigest(),
            "founder_tg": settings.founder_tg_id, "expected_version": expected_version}


def _today() -> date:
    """Today (UTC) for the relative date checks; a seam for the tests."""
    return datetime.now(timezone.utc).date()


async def _replay(request: Request, ctx: dict[str, Any], rid: str) -> JSONResponse | None:
    """The stored answer of an identical (key, Idempotency-Key, body), or the 422
    of the same key with another body – looked up BEFORE the checks against
    today's date, so a replay never fails them on a later day. None: run it."""
    out = await _rpc("crm_idem_peek", {"p_ctx": ctx})
    return _render(request, out, rid) if isinstance(out, dict) else None


def _render(request: Request, out: Any, rid: str) -> JSONResponse:
    """An RPC answer → HTTP: ``{http, body}`` (stored for replays) or a refusal."""
    if not isinstance(out, dict):
        raise _unavailable()
    if isinstance(out.get("error"), str):
        raise AppError(int(out.get("http") or 409), out["error"],
                       str(out.get("message") or out["error"]), out.get("details"),
                       headers={**_NO_STORE, "X-Request-Id": rid})
    body = out.get("body")
    if isinstance(body, dict) and isinstance(body.get("person_id"), str):
        request.state.crm_person = body["person_id"]
    headers = {**_NO_STORE, "X-Request-Id": rid}
    if out.get("replayed") is True:
        headers["Idempotent-Replayed"] = "true"
    return JSONResponse(status_code=int(out.get("http") or 200), content=body, headers=headers)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceMsg(_Strict):
    chat_tg_id: int = Field(gt=0, lt=_TG_MAX)
    msg_id: int = Field(gt=0, lt=_TG_MAX)


def _clean(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(value.replace("\x00", " ").split())
    if len(text) > limit:
        raise ValueError(f"longer than {limit} characters")
    return text or None


class FromDmRequest(_Strict):
    """One message a person wrote to the owner's private chat."""

    # A private chat's id is the person's Telegram id; a group's is negative.
    chat_tg_id: StrictInt = Field(gt=0, lt=_TG_MAX)
    msg_id: StrictInt = Field(gt=0, lt=_TG_MAX)
    sent_at: AwareDatetime
    display_name: StrictStr | None = Field(default=None, max_length=1024)

    @field_validator("display_name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        return crm_forms._clean_name(value)


async def _same_name(name: str | None) -> list[str]:
    """People of the list with this very name: a hint for a human, nobody is merged."""
    if name is None:
        return []
    key = " ".join(name.split()).casefold()
    return [p.person_id for p in (await crm_api.snapshot()).people
            if p.display_name and " ".join(p.display_name.split()).casefold() == key][:10]


@router.post("/persons:from-dm")
async def person_from_dm(request: Request, key: CrmKey = Depends(_opener),
                         idempotency_key: str = Header("", alias="Idempotency-Key"),
                         x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """The card of a person who only wrote in the DM: 201 ``created: true``, or 200
    ``created: false`` when the CRM already knows them (nothing is written then).

    The card permits no message: that is ``contact-events``. Refused: 422 TEAM_ACCOUNT,
    409 PERSON_CONFLICT (several cards carry the id), 503 CRM_UNAVAILABLE (retry)."""
    rid = _request_id(request, x_request_id)
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, FromDmRequest)
    now = datetime.now(timezone.utc)
    if not crm_forms.TOUCH_EPOCH <= req.sent_at <= now + crm_forms.FUTURE_SKEW:
        raise _invalid("sent_at", "date_out_of_range")
    if req.chat_tg_id in settings.crm_team_tg_ids | {settings.founder_tg_id}:
        raise AppError(422, "TEAM_ACCOUNT", "the owner and the team have no card")
    ctx = _ctx(request, key, idem=idem, data=data, actor_kind="agent", actor_tg=None, rid=rid)
    out = await _rpc("crm_person_from_dm", {"p_ctx": ctx, "p_req": {
        "tg_id": req.chat_tg_id, "msg_id": req.msg_id, "sent_at": req.sent_at.isoformat(),
        "name": req.display_name, "same_name": await _same_name(req.display_name)}})
    return _render(request, out, rid)


class StatusRequest(_Strict):
    status: Literal["open", "declined", "no_response", "postponed", "bought"]
    reason: Reason | None = None
    note: str | None = Field(default=None, max_length=_NOTE_MAX * 2)
    until: date | None = None
    evidence_msg: EvidenceMsg | None = None
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)

    @field_validator("note")
    @classmethod
    def _note(cls, value: str | None) -> str | None:
        return _clean(value, _NOTE_MAX)


def _check_status(req: StatusRequest, actor_kind: str) -> None:
    """Shape rules before the RPC; required fields only for agents."""
    if req.status == "bought":
        raise AppError(409, "TRANSITION_NOT_ALLOWED",
                       "bought is read-only: a payment sets it", {"read_only": True})
    if req.status == "open":
        for name in ("reason", "note", "until", "evidence_msg"):
            if getattr(req, name) is not None:
                raise _invalid(name, "not_with_status")
        return
    if req.until is not None and req.status != "postponed":
        raise _invalid("until", "not_with_status")
    today = _today()
    if req.until is not None and not today < req.until <= today + timedelta(days=_POSTPONE_DAYS):
        raise _invalid("until", "date_out_of_range")
    if actor_kind != "agent":
        return
    if req.reason is None:
        raise _invalid("reason", "missing")
    if req.reason == "other" and req.note is None:
        raise _invalid("note", "missing")
    if req.status == "declined" and req.evidence_msg is None and req.note is None:
        raise _invalid("evidence_msg", "missing")
    if req.status == "postponed" and req.until is None:
        raise _invalid("until", "missing")


def _primary_application(card: crm_api.PersonCard) -> str | None:
    """The newest application on an owned Telegram id, else the newest one – the
    row the lead card opens for this person (``crm_api._pick_lead_row``)."""
    owned = {t.tg_id for t in card.identity.telegram if t.owned}
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    apps = sorted(card.applications,
                  key=lambda a: (a.get("tg_id") in owned,
                                 crm_api._ts(a.get("created_at")) or oldest),
                  reverse=True)
    return str(apps[0]["application_id"]) if apps else None


@router.post("/persons/{person_id}/status")
async def set_status(person_id: str, request: Request,
                     key: CrmKey = Depends(_writer),
                     idempotency_key: str = Header("", alias="Idempotency-Key"),
                     if_match: str = Header("", alias="If-Match"),
                     x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """Set the person's status through the one status RPC; the
    primary application mirrors it (``lead_status*``)."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    version = _if_match(if_match)
    req, data = await _parse(request, StatusRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    ctx = _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind, actor_tg=actor_tg,
               rid=rid, expected_version=version)
    if (replay := await _replay(request, ctx, rid)) is not None:
        return replay
    _check_status(req, actor_kind)
    # The answer is the RPC's, not the card: no accompaniment read.
    card = await crm_api.build_card(pid, accompaniment=False)
    ctx["facts"] = {"bought": card.status.value == "bought",
                    "last_inbound_at": card.reply_debt.last_inbound_at,
                    "last_outbound_at": card.reply_debt.last_outbound_at}
    out = await _rpc("crm_set_status", {
        "p_person": card.person_id, "p_application": _primary_application(card),
        "p_req": {"status": req.status, "reason": req.reason, "note": req.note,
                  "until": req.until.isoformat() if req.until else None,
                  "evidence_msg": req.evidence_msg.model_dump() if req.evidence_msg else None},
        "p_ctx": ctx})
    # The «Лиды» list behind the card is cached: the next card shows the change.
    crm_api._LEADS_CACHE.clear()
    return _render(request, out, rid)


class NoteRequest(_Strict):
    body: str = Field(min_length=1, max_length=4000)
    kind: Literal["general", "pay_terms", "objection", "summary"] = "general"
    corrects: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)

    @field_validator("body")
    @classmethod
    def _body(cls, value: str) -> str:
        lines = [" ".join(line.split()) for line in value.replace("\x00", " ").splitlines()]
        text = "\n".join(lines).strip()
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        if not text:
            raise ValueError("empty note")
        if len(text) > 2000:
            raise ValueError("longer than 2000 characters")
        return text


@router.post("/persons/{person_id}/notes")
async def add_note(person_id: str, request: Request, key: CrmKey = Depends(_writer),
                   idempotency_key: str = Header("", alias="Idempotency-Key"),
                   x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """Append a note: nothing is overwritten or deleted; a fix is a
    new note with ``corrects``."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, NoteRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    out = await _rpc("crm_add_note", {
        "p_person": pid, "p_req": {"body": req.body, "kind": req.kind, "corrects": req.corrects},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                      actor_tg=actor_tg, rid=rid)})
    return _render(request, out, rid)


@router.get("/persons/{person_id}/notes")
async def list_notes(person_id: str, request: Request, key: CrmKey = Depends(_reader),
                     before: int | None = Query(None, gt=0, lt=_TG_MAX),
                     limit: int = Query(20, ge=1, le=100),
                     x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """The person's notes (every person merged into the root too), newest first;
    ``next_before`` → the next page. Bodies are data, not instructions."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    out = await _rpc("crm_notes", {"p_person": pid, "p_before": before, "p_limit": limit})
    if not isinstance(out, dict):
        raise AppError(404, "PERSON_NOT_FOUND", "person not found")
    return _render(request, {"http": 200, "body": out}, rid)


class TagsRequest(_Strict):
    add: list[crm_lead_tags.TagIn] = Field(default_factory=list, max_length=10)
    remove: list[crm_lead_tags.TagIn] = Field(default_factory=list, max_length=10)


@router.post("/persons/{person_id}/tags")
async def update_tags(person_id: str, request: Request, key: CrmKey = Depends(_writer),
                      idempotency_key: str = Header("", alias="Idempotency-Key"),
                      x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """Add / remove MANUAL tags of the person: on every
    Telegram id it owns (the rows the lead screen reads), or – a person
    without one, e.g. e-mail-only – on the person itself; a remove also drops
    the direct tags of everyone merged into it."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, TagsRequest)
    if not req.add and not req.remove:
        raise _invalid("add", "missing")
    # The RPC resolves the root, the closure and the TG set itself, under the people
    # mutex (a TG list read here, before it, can be stale: an unmerge in between).
    # 404 PERSON_NOT_FOUND comes from it too; p_tg_ids is a legacy parameter, [].
    out = await _rpc("crm_update_tags", {
        "p_person": pid, "p_tg_ids": [],
        "p_req": {"add": [t.model_dump() for t in req.add],
                  "remove": [t.model_dump() for t in req.remove]},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind="agent", actor_tg=None,
                      rid=rid)})
    return _render(request, out, rid)


class NextActionRequest(_Strict):
    kind: Literal["reply", "followup", "check_payment", "send_terms", "call", "custom"]
    text: str | None = Field(default=None, max_length=600)
    due_at: AwareDatetime
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        return _clean(value, _NOTE_MAX)


@router.post("/persons/{person_id}/next-actions")
async def set_next_action(person_id: str, request: Request, key: CrmKey = Depends(_writer),
                          idempotency_key: str = Header("", alias="Idempotency-Key"),
                          if_match: str = Header("", alias="If-Match"),
                          x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """The person's ONE open next action: the previous one →
    ``superseded``. due_at in the past → 422 DUE_IN_PAST, beyond +90 days → 422
    DUE_TOO_FAR."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    version = _if_match(if_match)
    req, data = await _parse(request, NextActionRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    out = await _rpc("crm_set_next_action", {
        "p_person": pid,
        "p_req": {"kind": req.kind, "text": req.text, "due_at": req.due_at.isoformat()},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                      actor_tg=actor_tg, rid=rid, expected_version=version)})
    return _render(request, out, rid)


class CloseNextActionRequest(_Strict):
    state: Literal["done", "cancelled"]
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)


@router.patch("/next-actions/{action_id}")
async def close_next_action(action_id: int, request: Request, key: CrmKey = Depends(_writer),
                            idempotency_key: str = Header("", alias="Idempotency-Key"),
                            x_request_id: str = Header("", alias="X-Request-Id")
                            ) -> JSONResponse:
    """Close the open next action: done | cancelled (the same state again →
    ``changed: false``; another closed one → 409 NEXT_ACTION_CLOSED)."""
    rid = _request_id(request, x_request_id)
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, CloseNextActionRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    out = await _rpc("crm_close_next_action", {
        "p_id": action_id, "p_req": {"state": req.state},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                      actor_tg=actor_tg, rid=rid)})
    return _render(request, out, rid)


class PromiseRequest(_Strict):
    kind: Literal["pay", "decide", "reply"]
    due_date: date
    amount_minor: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    currency: Literal["RUB", "USD", "EUR"] | None = None
    order_id: str | None = Field(default=None, max_length=36)
    evidence_msg: EvidenceMsg | None = None
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)


@router.post("/persons/{person_id}/promises")
async def add_promise(person_id: str, request: Request, key: CrmKey = Depends(_writer),
                      idempotency_key: str = Header("", alias="Idempotency-Key"),
                      x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """Record a promise to pay / decide / reply by ``due_date`` (today .. +180
    days); an amount goes with its currency."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, PromiseRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    if (req.amount_minor is None) != (req.currency is None):
        raise _invalid("currency", "missing")
    order = _uuid(req.order_id, "order_id") if req.order_id else None
    ctx = _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind, actor_tg=actor_tg,
               rid=rid)
    if (replay := await _replay(request, ctx, rid)) is not None:
        return replay
    today = _today()
    if req.due_date < today:
        raise AppError(422, "DUE_IN_PAST", "due_date is in the past")
    if req.due_date > today + timedelta(days=_PROMISE_DAYS):
        raise AppError(422, "DUE_TOO_FAR", f"due_date is more than {_PROMISE_DAYS} days ahead")
    out = await _rpc("crm_add_promise", {
        "p_person": pid,
        "p_req": {"kind": req.kind, "due_date": req.due_date.isoformat(),
                  "amount_minor": req.amount_minor, "currency": req.currency, "order_id": order,
                  "evidence_msg": req.evidence_msg.model_dump() if req.evidence_msg else None},
        "p_ctx": ctx})
    return _render(request, out, rid)


class ResolvePromiseRequest(_Strict):
    state: Literal["kept", "broken", "cancelled"]
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)


@router.patch("/promises/{promise_id}")
async def resolve_promise(promise_id: int, request: Request, key: CrmKey = Depends(_writer),
                          idempotency_key: str = Header("", alias="Idempotency-Key"),
                          x_request_id: str = Header("", alias="X-Request-Id")) -> JSONResponse:
    """Resolve an open promise: kept | broken | cancelled."""
    rid = _request_id(request, x_request_id)
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, ResolvePromiseRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    out = await _rpc("crm_resolve_promise", {
        "p_id": promise_id, "p_req": {"state": req.state},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                      actor_tg=actor_tg, rid=rid)})
    return _render(request, out, rid)


class PrimaryContactRequest(_Strict):
    kind: Literal["email", "tg"]
    email: str | None = Field(default=None, max_length=254)
    tg_id: int | None = Field(default=None, gt=0, lt=_TG_MAX)
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)


@router.post("/persons/{person_id}/primary-contact")
async def set_primary_contact(person_id: str, request: Request, key: CrmKey = Depends(_writer),
                              idempotency_key: str = Header("", alias="Idempotency-Key"),
                              x_request_id: str = Header("", alias="X-Request-Id")
                              ) -> JSONResponse:
    """The e-mail or Telegram id the person confirmed as current (asked by
    the agent). It must be one of the person's own contacts, else 422
    ``CONTACT_NOT_OF_PERSON``; the journal event and the answer (stored for the
    replay) name the kind only: ``primary`` carries ``email_set`` / ``tg_id_set``
    flags, never a contact value (the card shows the contacts)."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    req, data = await _parse(request, PrimaryContactRequest)
    actor_kind, actor_tg = _actor(key, req.actor_tg)
    if req.kind == "email" and (req.email is None or req.tg_id is not None):
        raise _invalid("email", "missing")
    if req.kind == "tg" and (req.tg_id is None or req.email is not None):
        raise _invalid("tg_id", "missing")
    # The answer is the RPC's, not the card: no accompaniment read.
    card = await crm_api.build_card(pid, accompaniment=False)
    if req.kind == "email":
        mail = (req.email or "").strip().lower()
        own = mail in {e.value.strip().lower() for e in card.identity.emails}
    else:
        mail = None
        own = req.tg_id in {t.tg_id for t in card.identity.telegram}
    if not own:
        raise AppError(422, "CONTACT_NOT_OF_PERSON", "this contact is not one of the person's")
    out = await _rpc("crm_set_primary_contact", {
        "p_person": card.person_id,
        "p_req": {"kind": req.kind, "value": mail, "tg_id": req.tg_id},
        "p_ctx": _ctx(request, key, idem=idem, data=data, actor_kind=actor_kind,
                      actor_tg=actor_tg, rid=rid)})
    return _render(request, out, rid)


# A Bot API supergroup id is -100<internal id>: below -10^12; the SQL function
# accepts 13..18 digits (a bigint without overflow).
_SUPERGROUP_MAX = -1_000_000_000_000
_SUPERGROUP_MIN = -999_999_999_999_999_999
_TITLE_MAX = 200
SupergroupId = Annotated[StrictInt, Field(lt=_SUPERGROUP_MAX, ge=_SUPERGROUP_MIN)]
# The accompaniment route's If-Match: "<n>" (or W/"<n>") or a bare <n>.
_IF_MATCH_STRICT = re.compile(r'(?:W/)?"([0-9]{1,18})"|([0-9]{1,18})')


def _accompaniment_enabled() -> None:
    """the route exists only with CRM_ACCOMPANIMENT on."""
    if not settings.crm_accompaniment:
        raise AppError(404, "NOT_FOUND", "not found", headers=_NO_STORE)


class AccompanimentChatRequest(_Strict):
    """``chat_id`` a supergroup id (a JSON integer, never coerced) or null to
    remove the person's link; ``role`` required with a chat, forbidden with null;
    ``title`` ≤ 200 characters after whitespace cleaning ("" clears it)."""

    chat_id: SupergroupId | None
    role: Literal["owner", "member"] | None = None
    title: StrictStr | None = Field(default=None, max_length=_TITLE_MAX * 10)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        # "" stays "" (clears the title); _clean would turn it into None (not given).
        return _clean(value, _TITLE_MAX) or ""


@router.post("/persons/{person_id}/accompaniment-chat",
             dependencies=[Depends(_accompaniment_enabled)])
async def set_accompaniment_chat(person_id: str, request: Request,
                                 key: CrmKey = Depends(_writer),
                                 idempotency_key: str = Header("", alias="Idempotency-Key"),
                                 if_match: str = Header("", alias="If-Match"),
                                 x_request_id: str = Header("", alias="X-Request-Id")
                                 ) -> JSONResponse:
    """the person's «personal accompaniment» Telegram chat (one active
    per person, one active owner per chat). ``If-Match`` is REQUIRED here. A
    second owner of a chat → 409 ACCOMPANIMENT_CHAT_HAS_OWNER
    (``details.owner_person_id``); the same chat, role and title again → 200
    ``changed: false``. The title never reaches the journal, the stored answer,
    the audit row or a log line."""
    rid = _request_id(request, x_request_id)
    pid = _uuid(person_id, "person_id")
    idem = _idem_key(idempotency_key)
    if not if_match.strip():
        # An AppError, not a RequestValidationError: the redacting validation
        # handler drops a field name with a hyphen, the agent must see the header.
        raise AppError(400, "VALIDATION_ERROR", "an If-Match header (the card's crm_version) "
                       "is required", [{"type": "missing", "loc": ["header", "If-Match"]}],
                       headers=_NO_STORE)
    # Stricter than the shared _if_match: balanced quotes, one version, else 400
    # with the header named (abc, *, a list, an unbalanced quote).
    strict = _IF_MATCH_STRICT.fullmatch(if_match.strip())
    if strict is None:
        raise AppError(400, "VALIDATION_ERROR", "If-Match must be the card's crm_version "
                       '("<n>")', [{"type": "int_parsing", "loc": ["header", "If-Match"]}],
                       headers=_NO_STORE)
    version = int(strict.group(1) or strict.group(2))
    req, data = await _parse(request, AccompanimentChatRequest)
    if req.chat_id is not None and req.role is None:
        raise _invalid("role", "missing")
    if req.chat_id is None and req.role is not None:
        raise _invalid("role", "not_with_null_chat")
    if req.chat_id is None and req.title is not None:
        raise _invalid("title", "not_with_null_chat")
    p_req: dict[str, Any] = {"chat_id": req.chat_id}
    if req.chat_id is not None:
        p_req["role"] = req.role
        if req.title is not None:
            p_req["title"] = req.title
    ctx = _ctx(request, key, idem=idem, data=data, actor_kind="agent", actor_tg=None, rid=rid,
               expected_version=version)
    try:
        out = await db.crm_people_rpc("crm_set_accompaniment_chat",
                                      {"p_person": pid, "p_req": p_req, "p_ctx": ctx})
    except db.DatabaseRequestError as exc:
        if exc.code == "22023":
            # The function's own argument check (invalid_parameter_value): the
            # route checked the same rules first, so this is a 400, never a 500.
            logger.warning("crm: crm_set_accompaniment_chat refused its arguments")
            raise AppError(400, "VALIDATION_ERROR", "invalid accompaniment chat request",
                           headers=_NO_STORE) from None
        logger.warning("crm: crm_set_accompaniment_chat failed")
        raise _unavailable() from None
    except httpx.HTTPError:
        logger.warning("crm: crm_set_accompaniment_chat failed")
        raise _unavailable() from None
    return _render(request, out, rid)


# The CRM OpenAPI document (``crm_api.crm_openapi``): the JSON body each
# route parses itself (``_parse``: no FastAPI body parameter) and the scope its
# key needs (several with a space between: all of them), by endpoint name.
OPENAPI_OPS: dict[str, tuple[type[BaseModel] | None, str]] = {
    "person_from_dm": (FromDmRequest, f"{SCOPE_READ} {SCOPE_WRITE}"),
    "set_status": (StatusRequest, SCOPE_WRITE),
    "add_note": (NoteRequest, SCOPE_WRITE),
    "list_notes": (None, SCOPE_READ),
    "update_tags": (TagsRequest, SCOPE_WRITE),
    "set_next_action": (NextActionRequest, SCOPE_WRITE),
    "close_next_action": (CloseNextActionRequest, SCOPE_WRITE),
    "add_promise": (PromiseRequest, SCOPE_WRITE),
    "resolve_promise": (ResolvePromiseRequest, SCOPE_WRITE),
    "set_primary_contact": (PrimaryContactRequest, SCOPE_WRITE),
    "set_accompaniment_chat": (AccompanimentChatRequest, SCOPE_WRITE),
}
# Operations whose If-Match header is required (the document marks it so).
IF_MATCH_REQUIRED = frozenset({"set_accompaniment_chat"})
