"""CRM people layer — the people API: resolve, card, the queue of conflicts, merges.

Behind a ``crm:founder`` key (``crm_http.require_scope``: rate limit first, fail
closed). Endpoints:

  * GET  /crm/people-layer/people/resolve?tg_id=|application_id=|order_id=|registration_id=|email=
        → ``{person_id, rule}`` of the root person (exactly one key). A typed
        e-mail never resolves to a person on its own: without an owned address
        ``person_id`` is null and the people observing it are ``candidates``.
  * GET  /crm/people-layer/people/{person_id}  → the card: root after merges, links by
        source, observations, ownerships, open conflicts, merges
  * GET  /crm/people-layer/review              → the owner's queue of open conflicts
  * GET  /crm/people-layer/linker/health       → kill switch, last pass, open errors
  * POST /crm/people-layer/people/merge        → OWNER ONLY: ``{winner, loser, actor_tg}``;
        ``prior_decision`` – the owner's earlier kept-apart / dismissed decision
        on this pair (the merge still goes ahead), else null
  * POST /crm/people-layer/people/unmerge      → OWNER ONLY: ``{merge_id, actor_tg}``

Everything else is read-only. All the logic is in SQL (SECURITY DEFINER RPCs
under the people mutex); this module only validates, calls and masks. E-mails
leave this module masked (``mask_email``); nothing of a person is logged.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from app import db
from app.crm_http import _NO_STORE, _guard, mask_email, require_scope
from app.crm_keys import SCOPE_FOUNDER
from app.config import settings
from app.errors import AppError

logger = logging.getLogger(__name__)

_TG_MAX = 1 << 53
_REVIEW_MAX = 500
# GET /people/resolve: query parameter → crm_person_resolve kind.
_RESOLVE_KEYS = ("tg_id", "application_id", "order_id", "registration_id", "email")

router = APIRouter(prefix="/crm/people-layer", tags=["people-layer"],
                   dependencies=[Depends(require_scope(SCOPE_FOUNDER))])


async def _rpc(name: str, body: dict[str, Any]) -> Any:
    """One people RPC; a DB or transport failure (incl. a busy mutex, 55P03) → 503, retry."""
    try:
        return await db.crm_people_rpc(name, body)
    except (db.DatabaseRequestError, httpx.RequestError):
        logger.warning("crm people: %s failed", name)
        raise AppError(503, "CRM_UNAVAILABLE",
                       "people layer unavailable, retry the whole call") from None


def _mask(kind: Any, value: Any) -> Any:
    """An e-mail value → its mask; anything else as is."""
    if kind == "email" and isinstance(value, str):
        return mask_email(value)
    return value


def _mask_items(items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            out.append({**item, "value": _mask(item.get("kind"), item.get("value"))}
                       if "value" in item else dict(item))
    return out


def mask_card(card: dict[str, Any]) -> dict[str, Any]:
    """The card with every e-mail masked (observations, ownerships, conflicts)."""
    return {**card,
            "identities": _mask_items(card.get("identities")),
            "owners": _mask_items(card.get("owners")),
            "conflicts": _mask_items(card.get("conflicts"))}


def _uuid(raw: str, what: str) -> str:
    try:
        return str(uuid.UUID(raw.strip()))
    except (ValueError, AttributeError):
        raise AppError(400, "BAD_REQUEST", f"{what} must be a UUID") from None


def _require_owner(actor_tg: int) -> None:
    """Merges are the owner's decision only (the key holder passes who pressed)."""
    if actor_tg != settings.founder_tg_id:
        raise AppError(403, "OWNER_ONLY", "only the owner may merge or unmerge people")


# ── read ──────────────────────────────────────────────────────────────────────

@router.get("/people/resolve")
async def people_resolve(request: Request, response: Response,
                         tg_id: int | None = Query(None, gt=0, lt=_TG_MAX),
                         application_id: str | None = Query(None, max_length=36),
                         order_id: str | None = Query(None, max_length=36),
                         registration_id: str | None = Query(None, max_length=36),
                         email: str | None = Query(None, max_length=254)) -> dict[str, Any]:
    """A key → the root person and the rule (exactly one key per call)."""
    _guard(request, "crm-people-resolve", 300)
    response.headers.update(_NO_STORE)
    given = {k: v for k, v in (("tg_id", tg_id), ("application_id", application_id),
                               ("order_id", order_id), ("registration_id", registration_id),
                               ("email", email)) if v is not None}
    if len(given) != 1:
        raise AppError(400, "BAD_REQUEST", f"exactly one of {', '.join(_RESOLVE_KEYS)}")
    kind, value = next(iter(given.items()))
    if kind in ("application_id", "order_id", "registration_id"):
        value = _uuid(str(value), kind)
    out = await _rpc("crm_person_resolve", {"p_kind": kind, "p_value": str(value)})
    res = out if isinstance(out, dict) else {}
    body: dict[str, Any] = {"person_id": res.get("person_id"), "rule": res.get("rule")}
    if kind == "email":
        body["candidates"] = res.get("candidates") or []
    return body


@router.get("/people/{person_id}")
async def people_card(person_id: str, request: Request, response: Response) -> dict[str, Any]:
    """One person card (the root after merges); every e-mail masked."""
    _guard(request, "crm-people-card", 300)
    response.headers.update(_NO_STORE)
    card = await _rpc("crm_person_card", {"p_person": _uuid(person_id, "person_id")})
    if not isinstance(card, dict):
        raise AppError(404, "PERSON_NOT_FOUND", "person not found")
    return mask_card(card)


@router.get("/review")
async def review(request: Request, response: Response,
                 limit: int = Query(50, ge=1, le=_REVIEW_MAX)) -> dict[str, Any]:
    """Open conflicts and candidates, oldest first; addresses masked."""
    _guard(request, "crm-people-review", 120)
    response.headers.update(_NO_STORE)
    items = await _rpc("crm_review_list", {"p_limit": limit})
    return {"items": _mask_items(items)}


@router.get("/linker/health")
async def linker_health(request: Request, response: Response) -> dict[str, Any]:
    """Kill switch, last pass and its counters, open errors / conflicts."""
    _guard(request, "crm-people-health", 300)
    response.headers.update(_NO_STORE)
    out = await _rpc("crm_linker_health", {})
    return out if isinstance(out, dict) else {}


# ── owner-only mutations ──────────────────────────────────────────────────────

class MergeRequest(BaseModel):
    winner: str = Field(max_length=36)
    loser: str = Field(max_length=36)
    # Who made the decision: must be the owner.
    actor_tg: int = Field(gt=0, lt=_TG_MAX)
    reason: str | None = Field(default=None, max_length=300)


class UnmergeRequest(BaseModel):
    merge_id: int = Field(gt=0)
    actor_tg: int = Field(gt=0, lt=_TG_MAX)


@router.post("/people/merge")
async def people_merge(req: MergeRequest, request: Request,
                       response: Response) -> dict[str, Any]:
    """Merge loser into winner (both roots). ``status``: merged | refused + reasons."""
    _guard(request, "crm-people-merge", 30)
    response.headers.update(_NO_STORE)
    _require_owner(req.actor_tg)
    out = await _rpc("crm_person_merge", {
        "p_winner": _uuid(req.winner, "winner"), "p_loser": _uuid(req.loser, "loser"),
        "p_actor": f"owner:{req.actor_tg}", "p_reason": req.reason})
    return out if isinstance(out, dict) else {}


@router.post("/people/unmerge")
async def people_unmerge(req: UnmergeRequest, request: Request,
                         response: Response) -> dict[str, Any]:
    """Undo one merge by its exact change list. ``status``: undone | refused + reasons."""
    _guard(request, "crm-people-merge", 30)
    response.headers.update(_NO_STORE)
    _require_owner(req.actor_tg)
    out = await _rpc("crm_person_unmerge", {"p_merge_id": req.merge_id,
                                            "p_actor": f"owner:{req.actor_tg}"})
    res = out if isinstance(out, dict) else {}
    if "reasons" in res:
        res = {**res, "reasons": _mask_items(res["reasons"])}
    return res
