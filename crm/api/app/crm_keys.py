"""Agent keys of the CRM API ``/crm/v1`` – shared by the read (F0,
``app.crm_api``) and the write (F3, ``app.crm_write``) routers.

``crm:founder`` is never an AGENT
KEY's. An agent key = a key whose name resolves to a registered agent
(``crm_agent_of``, a table row linked to an agent, or a table / env
key named like one). Such a key never carries nor exercises ``crm:founder``
(anti-spam override, founder decisions, finishing another key's permit, the
registry writes – issuing / revoking keys): ``resolve`` drops the scope from
it, and refuses it again in the DB (no active agent row holds the scope,
the lookup strips it, the registry RPCs refuse an agent actor, no override
permit of an agent key, no agent under a founder key's name). ``crm:founder``
stays with keys of nobody: the screen's key and keys stored by hand.

Two sources, both read whatever ``CRM_WRITE`` is (the
write flag gates writes only, never the key source):

  * ``crm_api_keys``: the sha256 of the Bearer key is looked up by ``crm_key_lookup`` (the key list
    never leaves the DB); a revoked key is a 401 ``KEY_REVOKED``, an expired one
    a 401 ``KEY_EXPIRED``. Answers are cached ``_LOOKUP_TTL`` s per digest from
    the start of the request that read them (a revocation by another process
    takes effect within that; on this process at once, ``invalidate_lookups``);
    an answer older than that or read across an invalidation is read again (at
    most ``_LOOKUP_TRIES`` times, then 503 ``CRM_UNAVAILABLE``);
  * ``CRM_KEYS`` (env, F0): ``name:sha256hex:scope|scope`` entries,
    comma-separated, compared in constant time; an env key keeps working
    until a table row with the SAME name exists (a revoked one included).

The public demo (``CRM_PUBLIC_DEMO``) has neither source: the published key with
``crm:read`` is the only one, and the key table is never read.

Scopes: ``crm:read``, ``crm:write``,
``crm:contact``, ``crm:founder``; ``crm:lookup`` (only ``persons:lookup`` by
``tg_id``) and the ``agent:*`` scopes of the background agents on the intake
routes. Rate limits: per IP
before the key is known, then per key name (across all its IPs). Nothing here
logs a key, a digest or a header: only key names and codes.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import Request

from app import db, public_demo, ratelimit
from app.config import settings
from app.errors import AppError

logger = logging.getLogger(__name__)

# Defined here, not imported from app.crm_http: that module imports this one.
_NO_STORE = {"Cache-Control": "no-store"}

SCOPE_READ = "crm:read"
SCOPE_WRITE = "crm:write"
SCOPE_CONTACT = "crm:contact"
SCOPE_FOUNDER = "crm:founder"
# persons:lookup by a numeric tg_id only: no card, list, timeline, debts, no
# e-mail / phone / handle lookup (app.crm_api.lookup).
SCOPE_LOOKUP = "crm:lookup"
# The background agents (a DM watcher, an archiver, a note writer) on the intake
# routes they call (/crm/ingest/…): one scope per operation.
SCOPE_DM_ARCHIVE_WRITE = "agent:dm-archive:write"
SCOPE_DM_ARCHIVE_READ = "agent:dm-archive:read"
SCOPE_DM_EVENTS_WRITE = "agent:dm-events:write"
SCOPE_NOTES_WRITE = "agent:notes:write"
AGENT_SCOPES = frozenset((SCOPE_DM_ARCHIVE_WRITE, SCOPE_DM_ARCHIVE_READ,
                          SCOPE_DM_EVENTS_WRITE, SCOPE_NOTES_WRITE))
# Every scope a key may hold = the scope check of crm_api_keys.
SCOPES = frozenset((SCOPE_READ, SCOPE_WRITE, SCOPE_CONTACT, SCOPE_FOUNDER, SCOPE_LOOKUP,
                    *AGENT_SCOPES))
# Requests per minute: per IP before the key is checked (brute force cap), then
# per agent key once it is known (reads and writes share it).
IP_RL = 300
KEY_RL = 60
# A table lookup is reused this many seconds per key digest.
_LOOKUP_TTL = 5.0
_LOOKUP_CACHE: dict[tuple[str, str | None], tuple[float, Any]] = {}
_LOOKUP_MAX = 256
# The cache clock (a seam for the tests).
_clock = time.monotonic
# Bumped by invalidate_lookups(): a lookup that started under an older one is
# re-read, never stored nor returned. At most this many reads per request, then
# 503 (fail closed).
_LOOKUP_GEN = 0
_LOOKUP_TRIES = 3
_SCOPE_SPLIT = re.compile(r"[|+\s]+")
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class CrmKey:
    """One agent key: its name, sha256 and scopes."""

    name: str
    digest: bytes
    scopes: frozenset[str]


@functools.lru_cache(maxsize=8)
def parse_keys(raw: str) -> tuple[CrmKey, ...]:
    """``name:sha256hex:scope|scope`` entries, comma-separated; a malformed entry
    is skipped and logged by its position only. Cached per raw string: parsed
    (and warned about) once, not on every request."""
    keys: list[CrmKey] = []
    for n, entry in enumerate(raw.split(","), start=1):
        entry = entry.strip()
        if not entry:
            continue
        name, _, rest = entry.partition(":")
        digest, _, scopes = rest.partition(":")
        if not name.strip() or not _HEX64.fullmatch(digest.strip()):
            logger.warning("crm: CRM_KEYS entry #%d is malformed, skipped", n)
            continue
        keys.append(CrmKey(name=name.strip(), digest=bytes.fromhex(digest.strip()),
                           scopes=frozenset(s for s in _SCOPE_SPLIT.split(scopes) if s)))
    return tuple(keys)


def _env_key(digest: bytes) -> CrmKey | None:
    """The env key of a digest. Every configured key is compared (constant time,
    no early exit)."""
    matched: CrmKey | None = None
    for key in parse_keys(settings.crm_keys):
        if hmac.compare_digest(digest, key.digest):
            matched = key
    return matched


def invalidate_lookups() -> None:
    """Forget every cached lookup AND every lookup in flight on this process (a
    key revoked / an agent retired here): an answer read before the change is
    never stored, and its request reads again."""
    global _LOOKUP_GEN
    _LOOKUP_GEN += 1
    _LOOKUP_CACHE.clear()


async def _lookup_rpc(digest: bytes, env_name: str | None) -> Any:
    try:
        return await db.crm_people_rpc("crm_key_lookup", {"p_sha256": digest.hex(),
                                                              "p_env_name": env_name})
    except (db.DatabaseRequestError, httpx.RequestError):
        logger.warning("crm: key lookup failed")
        raise AppError(503, "CRM_UNAVAILABLE", "CRM data unavailable, retry the whole call",
                       headers=_NO_STORE) from None


async def _lookup(digest: bytes, env_name: str | None) -> Any:
    """``crm_key_lookup`` of a digest (+ the env key's name), cached
    ``_LOOKUP_TTL`` s counted from the START of the request that read it.

    Every answer – stored or returned – was read by a request that started less
    than ``_LOOKUP_TTL`` s ago and saw no ``invalidate_lookups`` (a revoke on
    this process) while in flight: another process's revoke authorises nothing
    after ``_LOOKUP_TTL`` s, this process's at once. An answer that fails either
    test is read again, at most ``_LOOKUP_TRIES`` times; then (and on a failed
    lookup) 503 ``CRM_UNAVAILABLE`` – never a stale answer, never a fall back."""
    cache_key = (digest.hex(), env_name)
    hit = _LOOKUP_CACHE.get(cache_key)
    if hit is not None and _clock() - hit[0] < _LOOKUP_TTL:
        return hit[1]
    for _ in range(_LOOKUP_TRIES):
        started, gen = _clock(), _LOOKUP_GEN
        out = await _lookup_rpc(digest, env_name)
        if gen == _LOOKUP_GEN and _clock() - started < _LOOKUP_TTL:
            if len(_LOOKUP_CACHE) >= _LOOKUP_MAX:
                _LOOKUP_CACHE.clear()
            _LOOKUP_CACHE[cache_key] = (started, out)
            return out
    logger.warning("crm: key lookup stale or invalidated %d times", _LOOKUP_TRIES)
    raise AppError(503, "CRM_UNAVAILABLE", "CRM data unavailable, retry the whole call",
                   headers=_NO_STORE)


async def resolve(authorization: str) -> tuple[CrmKey | None, str]:
    """The key of a ``Bearer`` header and, when there is none, why:
    ``UNAUTHORIZED`` | ``KEY_REVOKED`` | ``KEY_EXPIRED``. A failed table lookup
    → 503 ``CRM_UNAVAILABLE`` (never a silent fall back to env keys)."""
    scheme, _, given = authorization.partition(" ")
    if scheme.lower() != "bearer" or not given.strip():
        return None, "UNAUTHORIZED"
    digest = hashlib.sha256(given.strip().encode()).digest()
    if settings.public_demo:
        published = hashlib.sha256(settings.public_demo_key.encode()).digest()
        if not hmac.compare_digest(digest, published):
            return None, "UNAUTHORIZED"
        return CrmKey(name=public_demo.KEY_NAME, digest=digest,
                      scopes=frozenset((SCOPE_READ,))), ""
    env = _env_key(digest)
    # The key table is read whatever CRM_WRITE is – the
    # flag gates writes only. A revoked row always wins over an env key and a
    # table-issued key works with the flag off.
    out = await _lookup(digest, env.name if env is not None else None)
    row = out.get("key") if isinstance(out, dict) else None
    if isinstance(row, dict):
        if not isinstance(row.get("name"), str):
            return None, "UNAUTHORIZED"
        if row.get("revoked") is True:
            return None, "KEY_REVOKED"
        if row.get("expired") is True:
            return None, "KEY_EXPIRED"
        raw = row.get("scopes")
        scopes = frozenset(s for s in raw if isinstance(s, str)) if isinstance(raw, list) \
            else frozenset()
        return CrmKey(name=row["name"], digest=digest,
                      scopes=_founder_only_off_agents(scopes & SCOPES, row, "agent")), ""
    # The env key of a name the table does not hold yet (an unparsable answer:
    # no fallback).
    if env is not None and isinstance(out, dict) and out.get("env_name_in_table") is False:
        return CrmKey(name=env.name, digest=env.digest,
                      scopes=_founder_only_off_agents(env.scopes, out, "env_agent")), ""
    return None, "UNAUTHORIZED"


def _founder_only_off_agents(scopes: frozenset[str], answer: dict[str, Any],
                             field: str) -> frozenset[str]:
    """``crm:founder`` only for a key the lookup says is NO agent's:
    ``answer[field]`` False, or no such field at all (a database without the
    agent registry). True, null or anything else drops the scope (fail closed)."""
    if field not in answer or answer[field] is False:
        return scopes
    return scopes - {SCOPE_FOUNDER}


async def bearer_key(authorization: str) -> CrmKey | None:
    """The key of a ``Bearer`` header, or None (also when the lookup failed: the
    keyless ``/health`` answer stays available)."""
    try:
        key, _ = await resolve(authorization)
    except AppError:
        return None
    return key


async def require_key(request: Request, authorization: str, scope: str) -> CrmKey:
    """The agent key of a Bearer header with ``scope``. 429 per IP first, 401
    (with ``WWW-Authenticate``), 429 per key, 403 ``FORBIDDEN_SCOPE``."""
    return await require_any_key(request, authorization, (scope,))


async def require_any_key(request: Request, authorization: str,
                          scopes: tuple[str, ...],
                          mandatory_scopes: frozenset[str] = frozenset()) -> CrmKey:
    """``require_key`` for a key holding at least one of ``scopes``.

    ``mandatory_scopes`` (a subset of ``scopes``: the agent scopes of a route,
    e.g. ``crm:lookup`` on ``persons:lookup``) adds the limits of the agent
    path that ``PUBLIC_RL_ENABLED=false`` never lifts
    (``ratelimit.rate_limited(mandatory=True)``): per IP BEFORE the key is
    resolved (the caller is not known yet, so every caller of such a route),
    and per key for a key authorised only through one of those scopes. The
    legacy (switchable) limits and answers stay as they were.
    """
    # The same bucket and answer as app.crm_http._guard(request, "crm", …).
    # The public demo publishes its key: there the limits never switch off.
    public = settings.public_demo
    if ratelimit.rate_limited(f"crm:{ratelimit.client_ip(request)}", IP_RL, mandatory=public):
        raise AppError(429, "RATE_LIMITED", "too many requests")
    if mandatory_scopes and ratelimit.rate_limited(
            f"crmagent:ip:{ratelimit.client_ip(request)}", IP_RL, mandatory=True):
        raise AppError(429, "RATE_LIMITED", "too many requests",
                       headers={**_NO_STORE, "Retry-After": "60"})
    matched, code = await resolve(authorization)
    if matched is None:
        raise AppError(401, code, "a valid Bearer key is required",
                       headers={**_NO_STORE, "WWW-Authenticate": "Bearer"})
    request.state.crm_key = matched.name
    # Everybody holds the one key of the demo: its limit is counted per visitor.
    visitor = f":{ratelimit.client_ip(request)}" if public else ""
    if ratelimit.rate_limited(f"crmkey:{matched.name}{visitor}", KEY_RL, mandatory=public):
        raise AppError(429, "RATE_LIMITED", "too many requests",
                       headers={**_NO_STORE, "Retry-After": "60"})
    legacy_scopes = tuple(s for s in scopes if s not in mandatory_scopes)
    if (mandatory_scopes and not any(s in matched.scopes for s in legacy_scopes)
            and ratelimit.rate_limited(f"crmagent:key:{matched.name}", KEY_RL,
                                       mandatory=True)):
        raise AppError(429, "RATE_LIMITED", "too many requests",
                       headers={**_NO_STORE, "Retry-After": "60"})
    if not any(s in matched.scopes for s in scopes):
        # The default message (the route's first scope): a crm:* key refused on
        # persons:lookup reads the same with or without crm:lookup.
        raise AppError(403, "FORBIDDEN_SCOPE", f"the key lacks {scopes[0]}",
                       headers=_NO_STORE)
    return matched
