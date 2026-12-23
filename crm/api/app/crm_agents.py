"""CRM API ``/crm/v1``, phase F8 — the agents in the CRM: the
registry of the agents and their keys, key issue / revoke by an agent, the
agent's skills and rules, and its metrics.

The schema holds ``crm_agents*``, the journal stamp and ``crm_agent_metrics``.
Endpoints:

  reads – ``CRM_API`` (off: 404 like the whole prefix), key scope ``crm:read``:
  * GET   /agents                 the agents, each with its keys (table rows
        and the ``CRM_KEYS`` env key of its own name, ``source: env``,
        ``issued_at: null``) and current assignment; ``unregistered_keys`` =
        every key of no agent (env and table)
  * GET   /agents/{name}          one agent + its assignment history + the
        registry journal (who issued / revoked / assigned what, when)
  * GET   /agents/{name}/metrics  the agent's metrics + the founder's baseline
        row (+ an ``unknown`` row, actor_kind ``unknown``: our founder-account
        DM messages no permit claims and the owner did not mark «mine»,
        never credited to the founder); ``from`` / ``to`` (ISO 8601 with a zone; default the last 7 days,
        at most 90), ``group_by=skill_version``
  * GET   /agents:metrics         the same for every agent
  * GET   /agents/{name}/actions  the agent's last ``limit`` (default and max 20)
        actions over people, newest first: ``{agent, limit, actions: [{event_id,
        at, kind, label, person_id, display_name}]}`` – no text, contact or URL

  writes – ``CRM_API`` + ``CRM_WRITE`` (off: 404), key scope ``crm:founder``:
  * POST  /agents                 register an agent {name, owner, host, purpose,
        status} → 201; the same name again → 409 AGENT_EXISTS
  * PATCH /agents/{name}          owner / host / purpose / status; to
        ``retired`` revokes every active table key of the agent (``keys_revoked``,
        one journal row each, at once on this process); ``paused`` keeps them
  * POST  /agents/{name}/keys     issue a key {scopes, key_name?, expires_at?,
        note?} → 201 with the key ONCE (only its sha256 is stored); an empty or
        unknown scope → 422 SCOPES_INVALID; ``crm:founder`` is never issued here
        → 422 SCOPE_NOT_ISSUABLE (a founder key is stored by hand only: a stolen
        one must not mint a key that outlives its revocation)
  * POST  /agents/{name}/keys/{key_name}/revoke   → revoked_at; the old key
        answers 401 KEY_REVOKED within the 5 s lookup cache (at once on this
        process); an env key of the agent's name is revoked by a revoked row of
        its name (a row of the same name overrides the env key)
  * PUT   /agents/{name}/assignment {skills: [{name, version}], rules: [{ref,
        version?}], overrides: {…}} – an override may only TIGHTEN the server's
        anti-spam policy (else 422 OVERRIDE_WIDENS {field}); the skills'
        ``name@version,…`` longer than 200 → 422 VALIDATION_ERROR

No Idempotency-Key on these routes: a create / assignment repeated is a 409 /
the same state again, a revoke repeated answers ``changed: false``, and a key
issue is never replayed (its stored answer would hold the key): a retry issues
a new key – revoke the one you did not receive.

Security: no answer, log line or journal row carries a key or a whole sha256 –
only the key name and the first 8 hex of its sha256 (``sha256_prefix`` /
``key_sha8``). The journal (``crm_agent_log``) names the acting key the
same way. Reads are not part of the metrics and write no audit row (as the
other GET routes of /crm/v1): «who read what» is out of F8.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Path, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, field_validator

from app import crm_api, crm_keys, crm_write, db
from app.crm_http import _NO_STORE
from app.crm_keys import SCOPE_FOUNDER, SCOPE_READ, CrmKey, parse_keys, require_key
from app.crm_write import _invalid, _parse, _rpc, _Strict
from app.config import settings
from app.errors import AppError

logger = logging.getLogger(__name__)

# The delegation ceiling (a design decision): a crm:founder key
# issues any non-empty subset of these – every scope of the key table but
# crm:founder. The caller's OWN operational scopes do not bound it (a founder-only
# key onboards a watcher with agent:dm-archive:write without holding it); the issued key
# holds exactly the requested scopes. Mirrored by crm_agent_issue_key.
DELEGABLE_SCOPES = crm_keys.SCOPES - {SCOPE_FOUNDER}
NAME_PATTERN = r"^[a-z0-9][a-z0-9_.-]{0,39}$"
_NAME = re.compile(NAME_PATTERN)
_VERSION = r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$"
_HHMM = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
KEY_PREFIX = "crmkey_"
DEFAULT_DAYS = 7
MAX_DAYS = 90
_FLAGS = (("read", "crm:read"), ("write", "crm:write"), ("contact", "crm:contact"),
          ("founder", SCOPE_FOUNDER))
_METRIC_PARAMS = frozenset(("from", "to", "group_by"))
# The feed of an agent's last actions over people; no pagination (the screen
# shows the last 20), a bigger ``limit`` is capped like the other lists.
ACTIONS_MAX = 20
# crm_agent_assignments.skill_version (name@version,… of every skill).
SKILL_VERSION_MAX = 200


# ── routers ──────────────────────────────────────────────────────────────────

read_router = APIRouter(prefix="/crm/v1", tags=["crm"],
                        route_class=crm_api._AuditRoute,
                        dependencies=[Depends(crm_api._require_enabled)])
write_router = APIRouter(prefix="/crm/v1", tags=["crm"],
                         route_class=crm_write._WriteRoute,
                         dependencies=[Depends(crm_write._require_enabled)])


async def _reader(request: Request,
                  authorization: str = Header("", alias="Authorization")) -> CrmKey:
    return await require_key(request, authorization, SCOPE_READ)


async def _founder(request: Request,
                   authorization: str = Header("", alias="Authorization")) -> CrmKey:
    return await require_key(request, authorization, SCOPE_FOUNDER)


def _answer(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status, content=body, headers=dict(_NO_STORE))


def _ctx(key: CrmKey) -> dict[str, Any]:
    """The acting key for the registry journal: its name and sha256 prefix."""
    return {"actor": key.name, "actor_sha8": key.digest.hex()[:8]}


def _out(out: Any) -> JSONResponse:
    """An RPC answer ``{http, body}`` → HTTP; a refusal → its AppError."""
    if not isinstance(out, dict):
        raise crm_write._unavailable()
    if isinstance(out.get("error"), str):
        raise AppError(int(out.get("http") or 409), out["error"],
                       str(out.get("message") or out["error"]), out.get("details"),
                       headers=dict(_NO_STORE))
    body = out.get("body")
    if isinstance(body, dict):
        _with_flags(body)
    return _answer(body, int(out.get("http") or 200))


def _agent_name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise _invalid("name", "string_pattern_mismatch", "path")
    return name


def _with_flags(key: dict[str, Any]) -> dict[str, Any]:
    """``flags``: read / write / contact (send) / founder as separate booleans."""
    scopes = key.get("scopes")
    if isinstance(scopes, list):
        key["flags"] = {flag: scope in scopes for flag, scope in _FLAGS}
    return key


# ── registry reads ───────────────────────────────────────────────────────────


def _env_keys() -> dict[str, dict[str, Any]]:
    """The ``CRM_KEYS`` keys as registry rows: name, sha256 prefix, scopes."""
    out: dict[str, dict[str, Any]] = {}
    for k in parse_keys(settings.crm_keys):
        out[k.name] = _with_flags({
            "name": k.name, "source": "env", "sha256_prefix": k.digest.hex()[:8],
            "scopes": sorted(k.scopes), "issued_at": None, "expires_at": None,
            "revoked_at": None, "note": None, "state": "active"})
    return out


def _env_state(env: dict[str, dict[str, Any]], table_names: set[str]) -> None:
    """A row of the same name overrides the env key – whatever
    CRM_WRITE is (the key table is always read)."""
    for name, key in env.items():
        if name in table_names:
            key["state"] = "overridden"


def _merge_agent(agent: dict[str, Any], env: dict[str, dict[str, Any]]) -> dict[str, Any]:
    keys = agent.get("keys") if isinstance(agent.get("keys"), list) else []
    for key in keys:
        if isinstance(key, dict):
            _with_flags(key)
    if agent.get("name") in env:
        keys = [*keys, env[agent["name"]]]
    agent["keys"] = keys
    return agent


@read_router.get("/agents")
async def list_agents(request: Request, key: CrmKey = Depends(_reader)) -> JSONResponse:
    """Every agent with its keys and current skills / rules; the keys of no
    agent in ``unregistered_keys``. Key values and whole hashes are never shown."""
    crm_api._only_params(request, frozenset())
    out = await _rpc("crm_agents_read", {"p_name": None})
    if not isinstance(out, dict):
        raise crm_write._unavailable()
    agents = [a for a in out.get("agents") or [] if isinstance(a, dict)]
    unlinked = [k for k in out.get("unlinked_keys") or [] if isinstance(k, dict)]
    table_names = {k.get("name") for k in unlinked}
    table_names |= {k.get("name") for a in agents for k in a.get("keys") or []
                    if isinstance(k, dict)}
    env = _env_keys()
    _env_state(env, {n for n in table_names if isinstance(n, str)})
    names = {a.get("name") for a in agents}
    return _answer({
        "agents": [_merge_agent(a, env) for a in agents],
        "unregistered_keys": [*(_with_flags(k) for k in unlinked),
                              *(k for n, k in sorted(env.items()) if n not in names)],
        # Always true (the field stays for the screen's contract).
        "table_keys_active": True})


@read_router.get("/agents:metrics")
async def all_agents_metrics(request: Request, key: CrmKey = Depends(_reader)) -> JSONResponse:
    """The metrics of every agent over a period (+ the founder's baseline row)."""
    return _answer(await _metrics(request, None))


@read_router.get("/agents/{name}")
async def get_agent(request: Request, name: str = Path(...),
                    key: CrmKey = Depends(_reader)) -> JSONResponse:
    """One agent: profile, keys, current assignment, assignment history and
    the registry journal (newest first)."""
    crm_api._only_params(request, frozenset())
    out = await _rpc("crm_agents_read", {"p_name": _agent_name(name)})
    if not isinstance(out, dict) or not isinstance(out.get("agent"), dict):
        raise AppError(404, "AGENT_NOT_FOUND", "no such agent", headers=dict(_NO_STORE))
    env = _env_keys()
    table_names = {k.get("name") for k in out["agent"].get("keys") or [] if isinstance(k, dict)}
    _env_state(env, {n for n in table_names if isinstance(n, str)})
    out["agent"] = _merge_agent(out["agent"], env)
    return _answer(out)


# ── metrics ──────────────────────────────────────────────────────────────────


def _when(request: Request, field: str) -> datetime | None:
    raw = request.query_params.get(field)
    if raw is None or raw == "":
        return None
    try:
        at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise _invalid(field, "datetime_parsing", "query") from None
    if at.tzinfo is None:
        raise _invalid(field, "timezone_aware", "query")
    return at


def _now() -> datetime:
    """The metrics clock (the default period); a seam for the tests."""
    return datetime.now(timezone.utc)


async def _metrics(request: Request, agent: str | None) -> dict[str, Any]:
    """``crm_agent_metrics`` over ``from`` / ``to`` (default: the last 7
    days; 422 PERIOD_TOO_LONG beyond 90) and ``group_by``."""
    crm_api._only_params(request, _METRIC_PARAMS)
    group = request.query_params.get("group_by") or None
    if group not in (None, "skill_version"):
        raise _invalid("group_by", "literal_error", "query")
    to = _when(request, "to") or _now()
    frm = _when(request, "from") or to - timedelta(days=DEFAULT_DAYS)
    if frm >= to:
        raise _invalid("from", "greater_than_to", "query")
    if to - frm > timedelta(days=MAX_DAYS):
        raise AppError(422, "PERIOD_TOO_LONG", f"the period is at most {MAX_DAYS} days",
                       {"max_days": MAX_DAYS}, headers=dict(_NO_STORE))
    out = await _rpc("crm_agent_metrics", {
        "p_from": frm.isoformat(), "p_to": to.isoformat(), "p_agent": agent,
        "p_group": group, "p_now": None})
    if not isinstance(out, dict) or not isinstance(out.get("rows"), list):
        raise crm_write._unavailable()
    return out


@read_router.get("/agents/{name}/metrics")
async def agent_metrics(request: Request, name: str = Path(...),
                        key: CrmKey = Depends(_reader)) -> JSONResponse:
    """The agent's metrics over a period (+ the founder's baseline row). A key
    of no registered agent has a row as soon as it wrote; neither → 404."""
    out = await _metrics(request, _agent_name(name))
    # An agent's row: never the founder's baseline nor the «unknown» row.
    if not any(isinstance(r, dict) and r.get("agent") == name and r.get("actor_kind") == "agent"
               for r in out["rows"]):
        raise AppError(404, "AGENT_NOT_FOUND", "no such agent", headers=dict(_NO_STORE))
    return _answer(out)


# ── actions ──────────────────────────────────────────────────────────────────


async def _people_of(ids: set[str]) -> dict[str, tuple[str, str | None]]:
    """person id → (its ROOT person id, the root's display name). A merged-away
    person answers its root (``merged_into`` followed, at most ``_MERGE_DEPTH``
    steps, a loop stops it); a person with no row (cannot happen: the journal
    references ``crm_people``) stays itself, nameless."""
    rows: dict[str, dict[str, Any]] = {}
    todo = set(ids)
    for _ in range(crm_api._MERGE_DEPTH):
        todo = set(crm_api._valid_uuids(sorted(todo - rows.keys())))
        if not todo:
            break
        found = await crm_api._read(
            "crm_people", db.crm_people_merge_rows(sorted(todo)))
        rows.update({str(r["id"]): r for r in found if r.get("id")})
        todo = {str(r["merged_into"]) for r in found if r.get("merged_into")}
    out: dict[str, tuple[str, str | None]] = {}
    for pid in ids:
        cur, seen = pid, {pid}
        while (nxt := (rows.get(cur) or {}).get("merged_into")) and str(nxt) not in seen:
            cur = str(nxt)
            seen.add(cur)
        out[pid] = (cur, crm_api._str((rows.get(cur) or {}).get("display_name")))
    return out


@read_router.get("/agents/{name}/actions")
async def agent_actions(request: Request, name: str = Path(...),
                        key: CrmKey = Depends(_reader)) -> JSONResponse:
    """The agent's last actions over people (journal rows of its keys: a message
    reserved / sent, a status, a note, a next action, a promise, a tag, a payment
    link…), newest first, ``limit`` 1..20 (default 20). Each item: the event id,
    time, kind, a short Russian label, the ROOT person's id (a merged person
    answers its root) and that person's display name – never a text, contact,
    payment URL or payload. An agent with no actions: ``actions: []``; an unknown
    agent: 404 AGENT_NOT_FOUND."""
    crm_api._only_params(request, frozenset(("limit",)))
    limit = crm_api._limit(request.query_params.get("limit"), ACTIONS_MAX,
                               ACTIONS_MAX)
    agent = _agent_name(name)
    agent_id = await crm_api._read("crm_agents", db.crm_agent_id(agent))
    if agent_id is None:
        raise AppError(404, "AGENT_NOT_FOUND", "no such agent", headers=dict(_NO_STORE))
    rows = await crm_api._read(
        "crm_events", db.crm_agent_actions(
            agent_id, kinds=crm_api.action_kinds(), limit=limit))
    events = [(e, at) for e in rows if isinstance(e, dict)
              and (at := crm_api._ts(e.get("created_at"))) is not None]
    people = await _people_of({str(e["person_id"]) for e, _ in events if e.get("person_id")})
    actions: list[dict[str, Any]] = []
    for e, at in events:
        root, display = people.get(str(e.get("person_id")), (str(e.get("person_id")), None))
        actions.append({"event_id": e.get("id"), "at": at.isoformat(), "kind": e.get("kind"),
                        "label": crm_api.action_label(e), "person_id": root,
                        "display_name": display})
    return _answer({"agent": agent, "limit": limit, "actions": actions})


# ── writes ───────────────────────────────────────────────────────────────────


class AgentRequest(_Strict):
    name: str = Field(pattern=NAME_PATTERN)
    owner: str | None = Field(default=None, min_length=1, max_length=80)
    host: str | None = Field(default=None, min_length=1, max_length=120)
    purpose: str | None = Field(default=None, max_length=200)
    status: Literal["active", "paused", "retired"] = "active"

    @field_validator("name")
    @classmethod
    def _not_founder(cls, value: str) -> str:
        # The founder's baseline row of the metrics is named so.
        if value == "founder":
            raise ValueError("reserved name")
        return value


class AgentUpdateRequest(_Strict):
    owner: str | None = Field(default=None, min_length=1, max_length=80)
    host: str | None = Field(default=None, min_length=1, max_length=120)
    purpose: str | None = Field(default=None, max_length=200)
    status: Literal["active", "paused", "retired"] | None = None


class IssueKeyRequest(_Strict):
    scopes: list[str] = Field(max_length=20)
    key_name: str | None = Field(default=None, pattern=NAME_PATTERN)
    expires_at: AwareDatetime | None = None
    note: str | None = Field(default=None, max_length=200)


class SkillRef(_Strict):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    # The skill's version: a semver or a git short hash.
    version: str = Field(pattern=_VERSION)


class RuleRef(_Strict):
    # rules/sales.md, rules/offers/*.yaml …: a repository path.
    ref: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_./*-]{0,119}$")
    version: str | None = Field(default=None, pattern=_VERSION)

    @field_validator("ref")
    @classmethod
    def _no_parent(cls, value: str) -> str:
        if ".." in value:
            raise ValueError("no parent references")
        return value


class Overrides(_Strict):
    window_start: str | None = Field(default=None, pattern=_HHMM)
    window_end: str | None = Field(default=None, pattern=_HHMM)
    max_turns_per_silence: int | None = Field(default=None, ge=1, le=5)
    key_followups_per_day: int | None = Field(default=None, ge=1, le=1000)
    followup_after_hours: int | None = Field(default=None, ge=1, le=720)
    followup_cooldown_days: int | None = Field(default=None, ge=1, le=90)
    reply_within_minutes: int | None = Field(default=None, ge=1, le=60)


class AssignmentRequest(_Strict):
    skills: list[SkillRef] = Field(default_factory=list, max_length=10)
    rules: list[RuleRef] = Field(default_factory=list, max_length=20)
    overrides: Overrides = Field(default_factory=Overrides)


@write_router.post("/agents")
async def create_agent(request: Request, key: CrmKey = Depends(_founder)) -> JSONResponse:
    """Register an agent (step 1 of onboarding): name, owner, host, purpose."""
    req, _ = await _parse(request, AgentRequest)
    # Never an agent under the name of a crm:founder env key (it would turn
    # the founder proxy into an agent key); the table's are checked by the schema.
    founder_names = sorted(k.name for k in parse_keys(settings.crm_keys)
                           if SCOPE_FOUNDER in k.scopes)
    try:
        out = await _rpc("crm_agent_create", {
            "p_req": {**req.model_dump(), "founder_names": founder_names},
            "p_ctx": _ctx(key)})
    finally:
        # Always: a key named like the new agent is an agent
        # key now – this process drops its cached lookups (crm:founder, agent
        # false) at once; registered as retired, the legacy keys of its name are
        # revoked too. Also when the answer was lost after the commit.
        crm_keys.invalidate_lookups()
    return _out(out)


@write_router.patch("/agents/{name}")
async def update_agent(request: Request, name: str = Path(...),
                       key: CrmKey = Depends(_founder)) -> JSONResponse:
    """Change owner / host / purpose / status (active | paused | retired).
    Retired: the agent's active table keys are revoked (``keys_revoked``)."""
    req, data = await _parse(request, AgentUpdateRequest)
    if not data:
        raise _invalid("status", "missing")
    if "status" in data and req.status is None:
        raise _invalid("status", "missing")
    fields = req.model_dump(include=set(data))
    try:
        out = await _rpc("crm_agent_update", {
            "p_name": _agent_name(name), "p_req": fields, "p_ctx": _ctx(key)})
    finally:
        # Always: a PATCH to retired revokes the agent's keys, and a PATCH of an
        # already retired agent revokes what it still owns – this process
        # stops accepting them now, also when the answer was lost after the commit.
        crm_keys.invalidate_lookups()
    return _out(out)


@write_router.post("/agents/{name}/keys")
async def issue_key(request: Request, name: str = Path(...),
                    key: CrmKey = Depends(_founder)) -> JSONResponse:
    """Issue a key to the agent. The answer shows the key once (never again); only its
    sha256 is stored. Scopes: a non-empty subset of DELEGABLE_SCOPES (crm:read,
    crm:write, crm:contact = send, crm:lookup, agent:*), whatever the caller's
    own operational scopes; crm:founder → 422 SCOPE_NOT_ISSUABLE. Not
    idempotent: a retry issues another key."""
    agent = _agent_name(name)
    req, _ = await _parse(request, IssueKeyRequest)
    unknown = sorted({s for s in req.scopes if s not in crm_keys.SCOPES})
    if not req.scopes or unknown:
        raise AppError(422, "SCOPES_INVALID",
                       "scopes: a non-empty list of known scopes is required",
                       {"unknown": unknown}, headers=dict(_NO_STORE))
    if not set(req.scopes) <= DELEGABLE_SCOPES:
        # Known but outside the ceiling: crm:founder (stored by hand only).
        raise AppError(422, "SCOPE_NOT_ISSUABLE",
                       "crm:founder is not issued through the registry",
                       {"scopes": [SCOPE_FOUNDER]}, headers=dict(_NO_STORE))
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    out = await _rpc("crm_agent_issue_key", {
        "p_name": agent,
        "p_req": {"sha256": hashlib.sha256(secret.encode()).hexdigest(),
                  "scopes": list(dict.fromkeys(req.scopes)), "key_name": req.key_name,
                  "expires_at": req.expires_at.isoformat() if req.expires_at else None,
                  "note": req.note, "reserved_names": sorted(_env_keys())},
        "p_ctx": _ctx(key)})
    if isinstance(out, dict) and out.get("http") == 201 and isinstance(out.get("body"), dict):
        out["body"]["key"] = secret
    return _out(out)


@write_router.post("/agents/{name}/keys/{key_name}/revoke")
async def revoke_key(request: Request, name: str = Path(...), key_name: str = Path(...),
                     key: CrmKey = Depends(_founder)) -> JSONResponse:
    """Revoke a key of the agent (repeat: ``changed: false``). The old key is
    401 KEY_REVOKED within the 5 s lookup cache, at once on this process."""
    agent = _agent_name(name)
    if not _NAME.fullmatch(key_name):
        raise _invalid("key_name", "string_pattern_mismatch", "path")
    env = next((k for k in parse_keys(settings.crm_keys) if k.name == key_name), None)
    req: dict[str, Any] = {}
    if env is not None and key_name == agent:
        req["env"] = {"sha256": env.digest.hex(), "scopes": sorted(env.scopes)}
    try:
        out = await _rpc("crm_agent_revoke_key", {
            "p_name": agent, "p_key": key_name, "p_req": req, "p_ctx": _ctx(key)})
    finally:
        # This process stops accepting it now (also a lookup in flight, also
        # when the answer was lost after the commit); the others within
        # _LOOKUP_TTL of their lookup's start.
        crm_keys.invalidate_lookups()
    return _out(out)


@write_router.put("/agents/{name}/assignment")
async def set_assignment(request: Request, name: str = Path(...),
                         key: CrmKey = Depends(_founder)) -> JSONResponse:
    """Replace the agent's skills (name + version), rules and overrides. Every
    later journal row of the agent's keys carries the new skill_version."""
    agent = _agent_name(name)
    req, _ = await _parse(request, AssignmentRequest)
    if len(",".join(f"{s.name}@{s.version}" for s in req.skills)) > SKILL_VERSION_MAX:
        raise AppError(422, "VALIDATION_ERROR",
                       f"skills: name@version,… is longer than {SKILL_VERSION_MAX}",
                       {"field": "skills", "max_length": SKILL_VERSION_MAX},
                       headers=dict(_NO_STORE))
    return _out(await _rpc("crm_agent_assign", {
        "p_name": agent,
        "p_req": {"skills": [s.model_dump() for s in req.skills],
                  "rules": [r.model_dump(exclude_none=True) for r in req.rules],
                  "overrides": req.overrides.model_dump(exclude_none=True)},
        "p_ctx": _ctx(key)}))


# The CRM OpenAPI document (``crm_api.crm_openapi``): the JSON body each
# route parses itself and the scope its key needs, by endpoint name.
OPENAPI_READ_OPS: dict[str, tuple[type[BaseModel] | None, str]] = {
    "list_agents": (None, SCOPE_READ),
    "all_agents_metrics": (None, SCOPE_READ),
    "get_agent": (None, SCOPE_READ),
    "agent_metrics": (None, SCOPE_READ),
    "agent_actions": (None, SCOPE_READ),
}
OPENAPI_WRITE_OPS: dict[str, tuple[type[BaseModel] | None, str]] = {
    "create_agent": (AgentRequest, SCOPE_FOUNDER),
    "update_agent": (AgentUpdateRequest, SCOPE_FOUNDER),
    "issue_key": (IssueKeyRequest, SCOPE_FOUNDER),
    "revoke_key": (None, SCOPE_FOUNDER),
    "set_assignment": (AssignmentRequest, SCOPE_FOUNDER),
}
