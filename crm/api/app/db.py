"""Database reads and writes of the CRM.

Every call speaks the PostgREST dialect (``/rest/v1/<table>?col=eq.x``). By default
``app.pgrest`` answers it in-process over a plain PostgreSQL (``CRM_DATABASE_URL``);
with ``CRM_POSTGREST_URL`` set the same calls go to a real PostgREST / Supabase.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Sequence
from datetime import datetime, timezone
from typing import Any, Final

import httpx

from app import http_pool
from app.config import settings

logger = logging.getLogger(__name__)


def _headers(*, prefer: str | None = None) -> dict[str, str]:
    """Build PostgREST auth headers.

    Args:
        prefer: Optional `Prefer` header value (e.g. upsert resolution).

    Returns:
        Header dict with service-role auth.
    """
    headers = {
        "apikey": settings.postgrest_key,
        "Authorization": f"Bearer {settings.postgrest_key}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


def _base_url() -> str:
    """The PostgREST base URL; a placeholder host for the in-process ``app.pgrest``."""
    return settings.postgrest_url.rstrip("/") or "http://in-process"


def _rest_url(table: str) -> str:
    """Return the PostgREST endpoint for a table."""
    return f"{_base_url()}/rest/v1/{table}"


def _ilike_exact(value: str) -> str:
    """A PostgREST ``ilike`` pattern matching ``value`` case-insensitively.

    ``\\``, ``%`` and ``_`` are LIKE-escaped. PostgREST turns ``*`` into ``%``
    with no escape for a literal star, so ``*`` becomes the one-char wildcard
    ``_``: the pattern may then over-match, never under-match, and the caller
    re-checks every row for exact equality.
    """
    out = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "ilike." + out.replace("*", "_")


async def _fetch_all(table: str, params: dict[str, str],
                     page: int = 1000, max_rows: int | None = None) -> list[dict[str, Any]]:
    """Fetch EVERY matching row, paging past PostgREST's per-request row cap
    (commonly 1000) so no rows are silently dropped.

    `max_rows` bounds the accumulation — paging stops once at least that many rows
    are collected. Default None = fetch every matching row.
    """
    out: list[dict[str, Any]] = []
    offset = 0
    async with http_pool.acquire(20.0) as client:
        while True:
            q = dict(params)
            q["limit"] = str(page)
            q["offset"] = str(offset)
            resp = await client.get(_rest_url(table), params=q, headers=_headers())
            resp.raise_for_status()
            rows = resp.json()
            out.extend(rows)
            if len(rows) < page:
                return out
            if max_rows is not None and len(out) >= max_rows:
                return out
            offset += page


#: PostgREST / PostgreSQL codes of «this column does not exist» (missing).
_MISSING_COLUMN_CODES: Final = frozenset({"PGRST204", "42703"})


async def _paged_get(client: httpx.AsyncClient, table: str, *,
                     params: dict[str, str], select: str) -> list[dict[str, Any]]:
    """GET all rows for a filter, following PostgREST pages (1000/page)."""
    out: list[dict[str, Any]] = []
    offset = 0
    page = 1000
    while True:
        q = dict(params)
        q["select"] = select
        q["limit"] = str(page)
        q["offset"] = str(offset)
        resp = await client.get(_rest_url(table), params=q, headers=_headers())
        resp.raise_for_status()
        rows = resp.json() if resp.content else []
        out.extend(rows)
        if len(rows) < page:
            return out
        offset += page


async def insert_crm_application(body: dict[str, Any]) -> dict[str, Any]:
    """Insert one application and return the stored row.

    Every submission is its own row (NOT idempotent on email by design). The
    caller builds ``body`` from validated input; ``id`` / ``created_at`` come
    from the DB defaults.

    Args:
        body: Column values (name, email, telegram, role, business, task,
            experience, consent_at, utm, referrer, source).

    Returns:
        The inserted row, or an empty dict when PostgREST returned no row.
    """
    async with http_pool.acquire(15.0) as client:
        resp = await client.post(
            _rest_url("crm_applications"),
            json=body,
            headers=_headers(prefer="return=representation"),
        )
        resp.raise_for_status()
        rows = resp.json() if resp.content else []
    return rows[0] if rows else {}


async def crm_application_by_id(application_id: str) -> dict[str, Any] | None:
    """Fetch a CRM application by its canonical (dashed) uuid."""
    if not application_id:
        return None
    async with http_pool.acquire(15.0) as client:
        resp = await client.get(
            _rest_url("crm_applications"),
            params={"id": f"eq.{application_id}", "limit": "1"},
            headers=_headers(),
        )
        _raise_for_status_sanitized(resp, "crm_applications")
        rows = resp.json() if resp.content else []
    return rows[0] if rows else None


async def bind_crm_application_tg(*, application_id: str, tg_id: int,
                                       tg_username: str | None) -> bool:
    """CAS-bind a Telegram account to an application (first bind wins).

    The PATCH only matches while ``tg_id IS NULL``, so two concurrent binds
    cannot both win and an existing bind is never overwritten.

    Args:
        application_id: Canonical (dashed) application uuid.
        tg_id: Telegram user id.
        tg_username: Validated handle without «@», or None.

    Returns:
        True if THIS call performed the bind, False if the row was already
        bound (or is gone).
    """
    async with http_pool.acquire(15.0) as client:
        resp = await client.patch(
            _rest_url("crm_applications"),
            params={"id": f"eq.{application_id}", "tg_id": "is.null"},
            json={"tg_id": tg_id, "tg_username": tg_username,
                  "tg_linked_at": datetime.now(timezone.utc).isoformat()},
            headers=_headers(prefer="return=representation"),
        )
        resp.raise_for_status()
        rows = resp.json() if resp.content else []
    return bool(rows)


async def log_crm_application_tg_bind(*, application_id: str, tg_id: int,
                                           tg_username: str | None,
                                           outcome: str) -> None:
    """Append one bind attempt to the journal.

    Args:
        application_id: Canonical (dashed) application uuid.
        tg_id: Telegram user id of the attempt.
        tg_username: Validated handle without «@», or None.
        outcome: «bound» | «repeat» | «conflict».

    Raises:
        httpx.HTTPError: On a PostgREST error (the caller treats the journal as
            best-effort).
    """
    async with http_pool.acquire(15.0) as client:
        resp = await client.post(
            _rest_url("crm_application_tg_binds"),
            json={"application_id": application_id, "tg_id": tg_id,
                  "tg_username": tg_username, "outcome": outcome},
            headers=_headers(prefer="return=minimal"),
        )
        resp.raise_for_status()


_CRM_LEAD_TAG_COLS = "tg_id,kind,tag,origin,set_by,created_at,updated_at"
_CRM_LEAD_TAG_CHUNK = 200


async def crm_lead_tags(tg_ids: Sequence[int]) -> list[dict[str, Any]]:
    """Rows of ``crm_lead_tags`` of ``tg_ids`` (``in.()`` chunks of ≤200).

    Raises on a transport / PostgREST error (the caller decides best-effort).
    """
    ids = [str(int(t)) for t in tg_ids]
    out: list[dict[str, Any]] = []
    for i in range(0, len(ids), _CRM_LEAD_TAG_CHUNK):
        # A unique sort key: _fetch_all pages, a tie would move rows between pages.
        out += await _fetch_all("crm_lead_tags", {
            "select": _CRM_LEAD_TAG_COLS, "order": "tg_id.asc,kind.asc,tag.asc",
            "tg_id": f"in.({','.join(ids[i:i + _CRM_LEAD_TAG_CHUNK])})"})
    return out


async def crm_person_tags_of(tg_ids: Sequence[int],
                             people: Sequence[str]) -> list[dict[str, Any]]:
    """Tag contributions via ``crm_person_tags_of``: the
    ``tg:`` rows of ``tg_ids`` (``person_id`` null) and the direct ``person:``
    rows of every person whose root is in ``people`` (``person_id`` = the root).

    Raises on a transport / PostgREST error (the caller decides best-effort).
    """
    out = await crm_people_rpc("crm_person_tags_of", {
        "p_tg_ids": [int(t) for t in tg_ids], "p_people": [str(p) for p in people]})
    return [r for r in out if isinstance(r, dict)] if isinstance(out, list) else []


async def crm_lead_tag_tg_ids(*, kind: str | None, tag: str) -> list[dict[str, Any]]:
    """``[{tg_id}]`` carrying ``tag`` (of ``kind``, any kind when None) — the filter.

    Served by ``idx_crm_lead_tags_tag``. Raises on a transport / PostgREST error.
    """
    params = {"select": "tg_id", "tag": f"eq.{tag}", "order": "tg_id.asc,kind.asc"}
    if kind is not None:
        params["kind"] = f"eq.{kind}"
    return await _fetch_all("crm_lead_tags", params)


async def crm_lead_tags_facets(tg_ids: Sequence[int]) -> list[dict[str, Any]]:
    """``[{kind, tag, count}]`` via ``crm_lead_tags_facets``: one row
    per tg id given (a repeated tg id counts again), most used first.

    Raises on a transport / PostgREST error.
    """
    if not tg_ids:
        return []
    out = await _crm_ledger_rpc("crm_lead_tags_facets",
                                     {"p_tg_ids": [int(t) for t in tg_ids]})
    facets = out.get("facets")
    return facets if isinstance(facets, list) else []


async def crm_lead_tags_replace_auto(items: list[dict[str, Any]],
                                          set_by: str) -> dict[str, Any]:
    """AUTO replace via ``crm_lead_tags_replace_auto`` (one transaction).

    ``items`` = ``[{"tg_id", "kinds": [...], "tags": [{"kind", "tag"}]}]``.
    Returns ``{"deleted": n, "upserted": n, "tags": [<rows of these tg ids>]}``.
    """
    return await _crm_ledger_rpc("crm_lead_tags_replace_auto",
                                      {"p_items": items, "p_set_by": set_by})


async def crm_lead_tag_manual(*, tg_id: int, kind: str, tag: str, action: str,
                                   set_by: str) -> dict[str, Any]:
    """Manual add / remove of one tag via ``crm_lead_tag_manual``.

    Returns ``{"changed": bool, "tags": [<rows of this tg id>]}``.
    """
    return await _crm_ledger_rpc("crm_lead_tag_manual", {
        "p_tg_id": int(tg_id), "p_kind": kind, "p_tag": tag, "p_action": action,
        "p_set_by": set_by})


# ``stream`` is an INPUT of the money helpers (crm_common.is_main →
# crm_money.is_manual_invoice → paid_minor / remaining / next part): without
# it every part-paid invoice reads as 0 paid even though the query filters stream.
_CRM_ORDER_COLS = (
    "id,stream,application_id,name,email,phone,telegram,bind_tg,bind_username,tier,wave,"
    "amount_minor,currency,status,provider,chosen_method,chosen_method_at,"
    "created_at,updated_at,paid_at,utm,"
    # manual invoice orders paid in parts.
    "payer_type,amount_paid_minor,invoice_sent_at,installments,"
    "expected_amount_minor,expected_currency")
_CRM_APP_COLS = (
    "id,name,email,telegram,tg_id,tg_username,tg_linked_at,dm_contacted_at,"
    "dm_marked_by,created_at,utm,referrer,terms_sent_at,last_dm_at,ai_note,ai_temp,"
    "ai_updated_at,role,business,task,experience,manual_note,manual_note_at,"
    "ai_declined,ai_pay_later,ai_pay_by,ai_invoice_sent,ai_invoice_sent_at,"
    # founder-confirmed closed-lead status + the AI suggestion.
    "lead_status,lead_status_reason,lead_status_note,lead_status_until,"
    "lead_status_at,lead_status_by,ai_status_suggest,ai_status_reason,"
    # who closed it (founder | ai) + the founder's last reopen.
    "lead_status_source,lead_status_reopened_at,"
    # dialog state: the funnel's «Новый» vs «В работе» (crm_funnel).
    "last_sender,last_founder_msg_at,last_lead_msg_at,"
    # The form's channel (the form's source slug).
    "source")
# DM-watch matching (dm-events): stage stamps + the dialog state.
_CRM_DM_APP_COLS = (
    "id,tg_id,created_at,dm_contacted_at,terms_sent_at,last_dm_at,last_sender,"
    "last_founder_msg_at,last_lead_msg_at,founder_msg_read,"
    # the AI auto-close on /crm/notes (open? reopened since the evidence?).
    "lead_status,lead_status_reopened_at")


class DatabaseRequestError(RuntimeError):
    """A PostgREST call failed. Carries the table and HTTP status ONLY.

    ``httpx.HTTPStatusError`` puts the full request URL (with the query string)
    into its message, and the main-stream lead lookups filter by e-mail / Telegram
    handle — so the unhandled-error logger would write PII into the logs.
    ``status``: PostgREST's HTTP status when it answered (None otherwise).
    ``code``: PostgREST's / Postgres's error code (``PGRST202``, ``23505``) when
    the body carried one of that shape; never the message, details or hint.
    """

    def __init__(self, message: str, status: int | None = None,
                 code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


# An error code as PostgREST / Postgres write it: nothing else of the body is kept.
_PGREST_CODE = re.compile(r"[A-Z0-9]{1,16}")


def _error_code(resp: httpx.Response) -> str | None:
    """The ``code`` of a PostgREST error body, only when it looks like a code."""
    try:
        body = resp.json()
    except ValueError:
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) and _PGREST_CODE.fullmatch(code) else None


def _raise_for_status_sanitized(resp: httpx.Response, table: str) -> None:
    """``raise_for_status`` without the URL/query in the error (still a 500)."""
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise DatabaseRequestError(
            f"database {table}: HTTP {exc.response.status_code}",
            status=exc.response.status_code, code=_error_code(exc.response)) from None


async def crm_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """All main-stream applications + all main-stream orders (paged), for the CRM.

    Returns:
        ``(applications, orders)`` — narrow column sets (questionnaire answers
        role/business/task/experience included for the CSV export).
    """
    async with http_pool.acquire(30.0) as client:
        apps = await _paged_get(client, "crm_applications", params={},
                                select=_CRM_APP_COLS)
        orders = await _paged_get(client, "crm_orders",
                                  params={"stream": "eq.main"},
                                  select=_CRM_ORDER_COLS)
    return apps, orders


_WEBINAR_STATS_COLS = ("id,event,source,name,email,phone,telegram,utm,tg_id,tg_username,"
                           "tg_linked_at,answers,answers_completed_at,created_at,"
                           # the DM watcher's fact (first message to the founder)
                           "dm_contacted_at")
# DM watcher: the narrow columns the dm-events stamp and the target list need.
_WEBINAR_DM_COLS = "id,tg_id,created_at,dm_contacted_at"


async def webinar_registration_rows() -> list[dict[str, Any]]:
    """Every webinar registration (all events, paged) for the funnel.

    Read-only (service role SELECT). Token, consent and
    client key columns are never selected.
    """
    async with http_pool.acquire(30.0) as client:
        return await _paged_get(client, "crm_registrations",
                                params={"order": "created_at.asc,id.asc"}, select=_WEBINAR_STATS_COLS)


async def webinar_rows_by_tg_ids(tg_ids: list[int]) -> list[dict[str, Any]]:
    """Webinar registrations bound to any of ``tg_ids`` (dm-events matching)."""
    ids = sorted({int(t) for t in tg_ids})
    if not ids:
        return []
    async with http_pool.acquire(15.0) as client:
        resp = await client.get(
            _rest_url("crm_registrations"),
            params={"tg_id": f"in.({','.join(str(i) for i in ids)})",
                    "select": _WEBINAR_DM_COLS, "limit": "5000"},
            headers=_headers(),
        )
        _raise_for_status_sanitized(resp, "crm_registrations")
        rows = resp.json() if resp.content else []
    return rows if isinstance(rows, list) else []


async def stamp_webinar_dm(*, registration_id: str, at: str) -> bool:
    """First-stamp ``dm_contacted_at`` of one registration (CAS on null); True when written."""
    async with http_pool.acquire(15.0) as client:
        resp = await client.patch(
            _rest_url("crm_registrations"),
            params={"id": f"eq.{registration_id}", "dm_contacted_at": "is.null"},
            json={"dm_contacted_at": at},
            headers=_headers(prefer="return=representation"),
        )
        _raise_for_status_sanitized(resp, "crm_registrations")
        rows = resp.json() if resp.content else []
    return bool(rows)


async def crm_applications_by_tg_ids(tg_ids: list[int]) -> list[dict[str, Any]]:
    """Applications bound to any of ``tg_ids`` (DM-watch / AI-notes matching).

    Args:
        tg_ids: Telegram user ids (already validated ints, at most a few hundred).

    Returns:
        Narrow rows: id, tg_id, the DM columns and the
        closed-lead status + last reopen (and the AI auto-close).
    """
    ids = sorted({int(t) for t in tg_ids})
    if not ids:
        return []
    async with http_pool.acquire(15.0) as client:
        resp = await client.get(
            _rest_url("crm_applications"),
            params={"tg_id": f"in.({','.join(str(i) for i in ids)})",
                    "select": _CRM_DM_APP_COLS,
                    "limit": "1000"},
            headers=_headers(),
        )
        resp.raise_for_status()
        rows = resp.json() if resp.content else []
    return rows if isinstance(rows, list) else []


# Sources of «a CRM person's Telegram id» for the DM archive guard (CRM F2,
# table → (filter, tg column). The waitlist has no numeric tg column (only
# a free-text handle), its people enter through the other sources. An
# acquisition touch a bot saw (a bot start, a gift, an order bind) or a card opened
# from the DM (crm_person_from_dm) – never a
# tg id typed into a signup form – so a person known only by a touch is
# archived without CRM_PERSON_READS.
ACQ_TOUCHES_TABLE = "crm_acq_touches"
_CRM_PERSON_TG_SOURCES: Final[tuple[tuple[str, dict[str, str], str], ...]] = (
    ("crm_applications", {}, "tg_id"),
    ("crm_registrations", {}, "tg_id"),
    ("crm_orders", {"stream": "eq.main"}, "bind_tg"),
    (ACQ_TOUCHES_TABLE, {"kind": "in.(bot_start,gift_claim,order_bind,dm_contact)"},
     "tg_id"),
)


def _missing_table(exc: BaseException) -> bool:
    """PostgREST's answer for a table not created yet (a backend deployed
    before its migration): 404 (42P01 / PGRST205)."""
    return (isinstance(exc, httpx.HTTPStatusError) and exc.response is not None
            and exc.response.status_code == 404)


async def crm_person_tg_ids(tg_ids: list[int], *, people_layer: bool,
                            strict: bool = False) -> set[int]:
    """Which of ``tg_ids`` belong to a CRM person (DM archive guard).

    One batched ``in.()`` read per source, run concurrently: a main-stream
    application, a webinar registration, a main-stream order's ``bind_tg`` and,
    with ``people_layer``, a live (not retracted) Telegram identity of the people
    layer (``crm_person_identities``, bot users, gifts, order members…).

    Args:
        tg_ids: Telegram user ids (already validated ints, at most a few hundred).
        people_layer: Also read ``crm_person_identities`` (``CRM_PERSON_READS``).
        strict: A failing source raises (a reader that must not take «not
            found» for a fact), instead of admitting only the other sources' ids.

    Returns:
        The subset of ``tg_ids`` found in any source.
    """
    ids = sorted({int(t) for t in tg_ids})
    if not ids:
        return set()
    wanted = f"in.({','.join(str(i) for i in ids)})"
    reads: list[tuple[str, dict[str, str], str]] = [
        (table, {**flt, col: wanted}, col)
        for table, flt, col in _CRM_PERSON_TG_SOURCES]
    if people_layer:
        reads.append(("crm_person_identities",
                      {"kind": "eq.tg_id", "retracted_at": "is.null", "value": wanted},
                      "value"))
    async with http_pool.acquire(15.0) as client:
        results = await asyncio.gather(*(
            _paged_get(client, table, params={**params, "order": "id.asc"},
                       select=col)
            for table, params, col in reads), return_exceptions=True)
    found: set[int] = set()
    for (table, _, col), rows in zip(reads, results):
        if isinstance(rows, BaseException):
            # One failing source must not block the archive: only ids
            # confirmed by the other sources are admitted.
            logger.warning("crm person tg source %s failed: %s", table, type(rows).__name__)
            # A missing touches table means no touches.
            if strict and not (table == ACQ_TOUCHES_TABLE and _missing_table(rows)):
                raise rows
            continue
        for row in rows:
            try:
                found.add(int(row.get(col)))
            except (TypeError, ValueError):
                continue
    return found & set(ids)


async def crm_dm_archived_tg_ids(tg_ids: Sequence[int], *,
                                     strict: bool = False) -> set[int]:
    """Which of ``tg_ids`` the DM archive keeps – the archive guard's rule
    (``crm_dm_archive``), also the CRM coverage: a CRM person's
    Telegram id (``crm_person_tg_ids``, the people layer with
    ``CRM_PERSON_READS``), never a team / test account.

    Args:
        tg_ids: Telegram user ids (already validated ints, at most a few hundred).
        strict: A failing source raises (the CRM coverage: a failed read is a
            503, never «not archived»); off, it admits nothing of its own.

    Returns:
        The subset of ``tg_ids`` the archive admits.
    """
    team = settings.crm_team_tg_ids
    lookup = sorted({int(t) for t in tg_ids} - team)
    if not lookup:
        return set()
    return await crm_person_tg_ids(lookup, people_layer=settings.crm_person_reads,
                                       strict=strict) - team


async def patch_crm_application(*, application_id: str, body: dict[str, Any],
                                     guard: dict[str, str] | None = None) -> bool:
    """Guarded PATCH of one application; True when the row matched (was written).

    ``guard`` adds PostgREST filters (e.g. ``{"dm_contacted_at": "is.null"}``) so a
    first-time stamp stays a compare-and-set and a concurrent run cannot overwrite it.
    """
    params = {"id": f"eq.{application_id}", **(guard or {})}
    async with http_pool.acquire(15.0) as client:
        resp = await client.patch(
            _rest_url("crm_applications"),
            params=params, json=body,
            headers=_headers(prefer="return=representation"),
        )
        _raise_for_status_sanitized(resp, "crm_applications")
        rows = resp.json() if resp.content else []
    return bool(rows)


_CRM_MEMBER_COLS = ("id,order_id,application_id,name,email,tg_id,tg_username,"
                         "added_by,created_at,removed_at,removed_by")


def _crm_instant(value: Any) -> datetime:
    """An ISO timestamp as an aware instant (unparseable / missing → the epoch)."""
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def crm_newest_entitled(orders: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The most recent ENTITLED main-stream order.

    Ordered by ``coalesce(paid_at, updated_at, created_at) desc`` (then
    ``created_at``) — the latest activity wins, so a newer comp / part-paid order
    is preferred over an older paid one (no «has paid_at first» bias).
    """
    from app.crm_common import is_entitled, is_main  # import-light module

    held = [o for o in orders if is_main(o) and is_entitled(o)]
    if not held:
        return None
    return max(held, key=lambda o: (
        _crm_instant(o.get("paid_at") or o.get("updated_at") or o.get("created_at")),
        _crm_instant(o.get("created_at"))))


async def crm_active_members() -> list[dict[str, Any]]:
    """Every ACTIVE member row (paged) — the lead list."""
    async with http_pool.acquire(30.0) as client:
        return await _paged_get(client, "crm_order_members",
                                params={"removed_at": "is.null"},
                                select=_CRM_MEMBER_COLS)


async def _crm_ledger_rpc(name: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST /rpc/<name> (a ledger / lead-tags function) → its jsonb dict."""
    async with http_pool.acquire(15.0) as client:
        resp = await client.post(
            f"{_base_url()}/rest/v1/rpc/{name}",
            json=body, headers=_headers())
        _raise_for_status_sanitized(resp, name)
        out = resp.json() if resp.content else {}
    if isinstance(out, list):
        out = out[0] if out else {}
    return out if isinstance(out, dict) else {}


# The manual money ledger: called by a person with SQL, never through the API.
_LEDGER_FUNCTIONS: Final = frozenset({"crm_record_order_payment", "crm_reverse_order_payment",
                                      "crm_cancel_manual_order"})


async def crm_people_rpc(name: str, body: dict[str, Any], *,
                         timeout: float = 15.0) -> Any:
    """POST /rpc/<name> of the people layer → its JSON (dict, list or None).

    Only ``crm_*`` functions; callers: the ``app.crm_people_api`` router and the
    ``app.crm_people_linker`` loop (a longer ``timeout``: the batch runs up to its
    20 s soft deadline plus the conflict refresh).
    """
    if not name.startswith("crm_") or name in _LEDGER_FUNCTIONS:
        raise ValueError("crm_people_rpc: not a people-layer function")
    async with http_pool.acquire(timeout) as client:
        resp = await client.post(
            f"{_base_url()}/rest/v1/rpc/{name}",
            json=body, headers=_headers())
        _raise_for_status_sanitized(resp, name)
        return resp.json() if resp.content else None


async def crm_acq_touch_record(touch: dict[str, Any]) -> dict[str, Any]:
    """Record one acquisition touch via ``crm_acq_touch_record``: a repeat
    of its ``source_ref`` is a no-op. Returns ``{recorded, id}``."""
    out = await crm_people_rpc("crm_acq_touch_record", {"p": touch})
    return out if isinstance(out, dict) else {}


_CRM_CHUNK = 200
# Chunks of the people names read at once (the snapshot's one bulk read).
_CRM_NAMES_CONCURRENCY = 4
_CRM_SOURCE_COLS: Final[dict[str, tuple[str, str]]] = {
    # table → (key column, select)
    "crm_applications": ("id", _CRM_APP_COLS + ",manual_note_by,ai_needs_reply"),
    "crm_orders": ("id", _CRM_ORDER_COLS),
    "crm_registrations": (
        "id", "id,event,source,name,email,phone,telegram,utm,tg_id,tg_username,"
              "tg_linked_at,answers_completed_at,created_at,dm_contacted_at"),
    "crm_bot_users": ("tg_id", "tg_id,username,first_seen,last_seen,opted_out,source,"
                                   "created_at"),
    # acquisition touches (the card's name, stage and first-touch source).
    "crm_acq_touches": ("id", "id,kind,source,tg_id,email,tg_username,name,occurred_at,"
                              "created_at"),
}
_CRM_DM_COLS = "chat_tg_id,msg_id,author,text,media_kind,sent_at"
# Where a Telegram handle is stored: (table, key column, handle column).
_CRM_HANDLE_COLS: Final[tuple[tuple[str, str, str], ...]] = (
    ("crm_applications", "id", "tg_username"),
    ("crm_registrations", "id", "tg_username"),
    ("crm_orders", "id", "bind_username"),
    ("crm_bot_users", "tg_id", "username"),
)
# Where a phone is stored (the people layer observes no phones).
_CRM_PHONE_TABLES: Final[tuple[str, ...]] = ("crm_orders", "crm_registrations")
# Loose candidates are read page by page (keyset on the key column, pages of
# _CRM_SEARCH_MAX) up to _CRM_SCAN_MAX rows per table; past the cap the
# caller says ``truncated`` instead of silently missing a match.
_CRM_SEARCH_MAX = 200
_CRM_SCAN_MAX = 5000


async def crm_gather(*aws: Awaitable[Any]) -> list[Any]:
    """``asyncio.gather`` that, when one fails (or the caller is cancelled),
    cancels and awaits the rest before raising: no orphan request keeps running
    after the read gave up."""
    tasks = [asyncio.ensure_future(a) for a in aws]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _crm_get(table: str, params: dict[str, str] | list[tuple[str, str]]
                       ) -> list[dict[str, Any]]:
    """One PostgREST GET (``params`` as pairs: one column filtered twice); the
    error carries the table and status only (no query)."""
    async with http_pool.acquire(15.0) as client:
        resp = await client.get(_rest_url(table), params=params, headers=_headers())
        _raise_for_status_sanitized(resp, table)
        rows = resp.json() if resp.content else []
    return rows if isinstance(rows, list) else []


async def _crm_scan(table: str, key: str, params: dict[str, str]
                        ) -> tuple[list[dict[str, Any]], bool]:
    """Every row of ``table`` matching ``params``, ordered by ``key`` and read in
    keyset pages, at most ``_CRM_SCAN_MAX`` rows. ``params`` must not filter
    on ``key``. Returns ``(rows, truncated)``: truncated = rows were left unread."""
    out: list[dict[str, Any]] = []
    last: Any = None
    while True:
        page = min(_CRM_SEARCH_MAX, _CRM_SCAN_MAX - len(out))
        if page <= 0:
            # At the cap: one probe row tells «more left» from «exactly the cap».
            probe = await _crm_get(table, {"select": key, key: f"gt.{last}",
                                               **{k: v for k, v in params.items()
                                                  if k != "select"},
                                               "order": f"{key}.asc", "limit": "1"})
            return out, bool(probe)
        query = {**params, "order": f"{key}.asc", "limit": str(page)}
        if last is not None:
            query[key] = f"gt.{last}"
        rows = await _crm_get(table, query)
        out += rows
        if len(rows) < page or rows[-1].get(key) is None:
            return out, False
        last = rows[-1][key]


# the inbound the AI's needs_reply was evaluated on. Read only with
# CRM_WRITE + CRM_CONTACTS on ; off, the selects are F2's.
_CRM_FLAG_BIND_COLS = "ai_needs_reply_inbound_at,ai_needs_reply_inbound_msg_id"


def _crm_with_bind(table: str, select: str) -> str:
    if (table == "crm_applications" and settings.crm_write
            and settings.crm_contacts):
        return f"{select},{_CRM_FLAG_BIND_COLS}"
    return select


async def crm_source_rows(table: str, ids: Sequence[str]) -> list[dict[str, Any]]:
    """The rows of one people-layer source table by their link ids (``in.()``
    chunks of ≤200). ``ids`` must already be valid keys (uuid / tg id)."""
    key, select = _CRM_SOURCE_COLS[table]
    select = _crm_with_bind(table, select)
    out: list[dict[str, Any]] = []
    uniq = sorted(set(ids))
    for i in range(0, len(uniq), _CRM_CHUNK):
        out += await _crm_get(table, {
            "select": select, key: f"in.({','.join(uniq[i:i + _CRM_CHUNK])})"})
    return out


async def crm_dm_messages(tg_ids: Sequence[int], *, limit: int,
                              author: str | None = None, after: str | None = None,
                              oldest_first: bool = False,
                              msg_ids: Sequence[int] | None = None,
                              since: str | None = None) -> list[dict[str, Any]]:
    """Archived DM messages of the given chats: newest first (or oldest
    first), optionally of one ``author`` (lead | founder), strictly after
    ``after`` / at or after ``since`` (ISO timestamps) and only the given
    ``msg_ids``."""
    if not tg_ids:
        return []
    direction = "asc" if oldest_first else "desc"
    params = {"select": _CRM_DM_COLS,
              "chat_tg_id": f"in.({','.join(str(int(t)) for t in sorted(set(tg_ids)))})",
              "order": f"sent_at.{direction},msg_id.{direction}", "limit": str(limit)}
    if author:
        params["author"] = f"eq.{author}"
    if after:
        params["sent_at"] = f"gt.{after}"
    elif since:
        params["sent_at"] = f"gte.{since}"
    if msg_ids:
        params["msg_id"] = f"in.({','.join(str(int(m)) for m in sorted(set(msg_ids)))})"
    return await _crm_get("crm_dm_messages", params)


async def crm_dm_chat_status(tg_ids: Sequence[int]) -> set[int]:
    """The Telegram ids of ``tg_ids`` the DM archiver has a verdict on (
    'covered' or 'no_dialog') – the archive coverage of the CRM. One row per
    chat, so a chunk of a few hundred ids is one page."""
    ids = sorted({int(t) for t in tg_ids})
    if not ids:
        return set()
    rows = await _crm_get("crm_dm_chat_status", {
        "select": "tg_id", "tg_id": f"in.({','.join(str(t) for t in ids)})",
        "limit": str(len(ids))})
    out: set[int] = set()
    for row in rows:
        try:
            out.add(int(row.get("tg_id")))
        except (TypeError, ValueError):
            continue
    return out


async def crm_merged_into(person_ids: Sequence[str]
                              ) -> tuple[list[dict[str, Any]], bool]:
    """``([{id, merged_into}], truncated)`` of the people merged straight into
    ``person_ids``."""
    if not person_ids:
        return [], False
    return await _crm_scan("crm_people", "id", {
        "select": "id,merged_into",
        "merged_into": f"in.({','.join(sorted(set(person_ids)))})"})


async def crm_rows_by_handle(handle: str) -> tuple[list[tuple[str, str]], bool]:
    """Source rows ``(table, id)`` whose stored Telegram handle equals ``handle``
    (case-insensitive, without «@»), and whether a table hit the scan cap."""
    want = handle.casefold()
    out: list[tuple[str, str]] = []
    truncated = False
    for table, key, col in _CRM_HANDLE_COLS:
        rows, cut = await _crm_scan(table, key, {"select": f"{key},{col}",
                                                     col: _ilike_exact(handle)})
        truncated = truncated or cut
        out += [(table, str(r[key])) for r in rows
                if str(r.get(col) or "").strip().lstrip("@").casefold() == want
                and r.get(key) is not None]
    return out, truncated


def phone_digits(value: Any) -> str:
    """The last 10 digits of a phone (the CRM's comparison key), or ``""``."""
    return re.sub(r"\D", "", str(value or ""))[-10:]


async def crm_rows_by_phone(digits: str) -> tuple[list[tuple[str, str]], bool]:
    """Source rows ``(table, id)`` whose phone ends with the same 10 digits as
    ``digits`` (formatting ignored: ``+7 (999) 123-45-67`` = ``89991234567``), and
    whether a table hit the scan cap. The ``like`` pattern is loose (any phone
    holding those digits in order), so every candidate page is read: an exact
    match past the first page is never lost."""
    want = phone_digits(digits)
    # Open at both ends: a stored «… 45-67 (раб.)» still holds the digits in order.
    pattern = "like.*" + "*".join(want) + "*"
    out: list[tuple[str, str]] = []
    truncated = False
    for table in _CRM_PHONE_TABLES:
        rows, cut = await _crm_scan(table, "id", {"select": "id,phone", "phone": pattern})
        truncated = truncated or cut
        out += [(table, str(r["id"])) for r in rows
                if r.get("id") is not None and phone_digits(r.get("phone")) == want]
    return out, truncated


_CRM_PAGE = 1000
_CRM_SNAPSHOT_MAX = 100_000
# Columns the snapshot reads per source table (no form answers, no tokens, no
# provider ids); the applications add the watcher's queue verdict.
_CRM_SNAPSHOT_COLS: Final[dict[str, tuple[str, str]]] = {
    "crm_applications": (
        "id", "id,name,email,tg_id,tg_username,tg_linked_at,created_at,dm_contacted_at,"
              "terms_sent_at,last_dm_at,last_lead_msg_at,last_founder_msg_at,ai_needs_reply,"
              "ai_updated_at,ai_temp,lead_status,lead_status_at,lead_status_by,lead_status_reopened_at,"
              "manual_note_at,followup_kind,followup_due_at,followup_updated_at"),
    "crm_orders": _CRM_SOURCE_COLS["crm_orders"],
    "crm_registrations": _CRM_SOURCE_COLS["crm_registrations"],
    "crm_waitlist": ("id", "id,name,email,source,created_at"),
    # acquisition touches (bot start / gift / bind / form signup).
    "crm_acq_touches": _CRM_SOURCE_COLS["crm_acq_touches"],
}
_CRM_DM_SCAN_COLS = "id,chat_tg_id,msg_id,author,sent_at"
# The snapshot's DM scan reads at most this many rows.
_CRM_DM_SCAN_MAX = _CRM_SNAPSHOT_MAX


async def crm_keyset(table: str, key: str, params: dict[str, str], *,
                         cap: int | None = None, desc: bool = False
                         ) -> tuple[list[dict[str, Any]], bool]:
    """Rows of ``table`` matching ``params``, read in keyset pages of
    ``_CRM_PAGE`` on the unique ``key`` (ascending, or descending), at most
    ``cap`` rows (default ``_CRM_SNAPSHOT_MAX``). ``params`` must not filter on
    ``key``. Returns ``(rows,
    truncated)``: truncated = rows were left unread."""
    direction, op = ("desc", "lt") if desc else ("asc", "gt")
    cap = _CRM_SNAPSHOT_MAX if cap is None else cap
    out: list[dict[str, Any]] = []
    last: Any = None
    while True:
        page = min(_CRM_PAGE, cap - len(out))
        if page <= 0:
            probe = await _crm_get(table, {"select": key, key: f"{op}.{last}",
                                               **{k: v for k, v in params.items()
                                                  if k != "select"},
                                               "order": f"{key}.{direction}", "limit": "1"})
            return out, bool(probe)
        query = {**params, "order": f"{key}.{direction}", "limit": str(page)}
        if last is not None:
            query[key] = f"{op}.{last}"
        rows = await _crm_get(table, query)
        out += rows
        if len(rows) < page or rows[-1].get(key) is None:
            return out, False
        last = rows[-1][key]


async def crm_links(table: str) -> tuple[list[dict[str, Any]], bool]:
    """``[{source_id, person_id}]`` of every people-layer link of one source table."""
    return await crm_keyset("crm_person_links", "source_id", {
        "select": "source_id,person_id", "source_table": f"eq.{table}"})


async def crm_merged_people() -> tuple[list[dict[str, Any]], bool]:
    """``[{id, merged_into}]`` of every merged-away person (roots are the rest)."""
    return await crm_keyset("crm_people", "id", {
        "select": "id,merged_into", "merged_into": "not.is.null"})


async def crm_reply_flags(tg_ids: list[int]) -> list[dict[str, Any]]:
    """The AI's needs_reply flag of the applications of ``tg_ids`` with the inbound
    it was evaluated on (``ai_needs_reply_inbound_at`` / ``_msg_id``;
    CRM_CONTACTS only)."""
    ids = sorted({int(t) for t in tg_ids})
    if not ids:
        return []
    return await _crm_get("crm_applications", {
        "select": "id,tg_id,ai_needs_reply," + _CRM_FLAG_BIND_COLS,
        "tg_id": f"in.({','.join(str(i) for i in ids)})", "limit": "1000"})


async def crm_states() -> tuple[list[dict[str, Any]], bool]:
    """Every ``crm_state`` row (CRM_WRITE) with the fields the
    list and the debts read."""
    return await crm_keyset("crm_state", "person_id", {
        "select": "person_id,status,status_reason,status_note,status_until,status_source,"
                  "status_at,status_by,status_by_tg,reopened_at,primary_email,version,"
                  "updated_at"})


async def crm_multi_part_turns() -> tuple[list[dict[str, Any]], bool]:
    """``[{id, chat_tg_id, msg_ids, parts}]`` of every confirmed founder-DM permit of
    more than 2 parts (soft mode, up to 3): the messages it claims
    (``msg_ids``, not the declared ``parts``) are ONE turn, more than the
    archive-only cap of 2 (CRM_CONTACTS only)."""
    return await crm_keyset("crm_contact_permits", "id", {
        "select": "id,chat_tg_id,msg_ids,parts", "parts": "gt.2", "state": "eq.confirmed",
        "channel": "eq.founder_dm"})


async def crm_policy() -> dict[str, Any] | None:
    """The one ``crm_policy`` row (CRM_CONTACTS): the follow-up
    window and the anti-spam limits the reservation RPC enforces; None when absent."""
    # select=*: a column a later migration adds (client_care_per_day) may
    # be absent on an older schema; the parser (_policy_of) defaults it.
    rows = await _crm_get("crm_policy", {"select": "*", "id": "eq.1"})
    return rows[0] if rows and isinstance(rows[0], dict) else None


async def crm_table(table: str) -> tuple[list[dict[str, Any]], bool]:
    """Every row of one lead source table, the snapshot's narrow columns."""
    key, select = _CRM_SNAPSHOT_COLS[table]
    return await crm_keyset(table, key, {
        "select": _crm_with_bind(table, select)})


async def crm_payment_journal() -> tuple[list[dict[str, Any]], bool]:
    """``[{id, person_id, kind, payload}]`` of the ``payment_link_issued`` /
    ``payment_received`` events of every person (``crm_events``; the payload of
    these kinds holds ids and amounts only). The CRM list's main-sale segment reads it
    once per snapshot build."""
    return await crm_keyset("crm_events", "id", {
        "select": "id,person_id,kind,payload",
        "kind": "in.(payment_link_issued,payment_received)"})


async def crm_people_names(ids: Sequence[str]) -> list[dict[str, Any]]:
    """``[{id, display_name}]`` of the given people (``in.()`` chunks); ``ids`` must
    be valid uuids."""
    uniq = sorted(set(ids))
    sem = asyncio.Semaphore(_CRM_NAMES_CONCURRENCY)

    async def chunk(part: list[str]) -> list[dict[str, Any]]:
        async with sem:
            return await _crm_get("crm_people", {
                "select": "id,display_name", "id": f"in.({','.join(part)})"})

    outs = await crm_gather(*(chunk(uniq[i:i + _CRM_CHUNK])
                                  for i in range(0, len(uniq), _CRM_CHUNK)))
    return [r for out in outs for r in out]


async def _crm_dm_older(since: str, cursor: tuple[str, int] | None,
                            limit: int) -> list[dict[str, Any]]:
    """Up to ``limit`` archived DM messages sent at/after ``since``, newest first by
    ``(sent_at, id)``, strictly past ``cursor`` (the last row read) in that order."""
    base = [("select", _CRM_DM_SCAN_COLS), ("order", "sent_at.desc,id.desc")]
    if cursor is None:
        return await _crm_get("crm_dm_messages", [
            *base, ("sent_at", f"gte.{since}"), ("limit", str(limit))])
    at, last_id = cursor
    rows = await _crm_get("crm_dm_messages", [
        *base, ("sent_at", f"eq.{at}"), ("id", f"lt.{last_id}"), ("limit", str(limit))])
    if len(rows) < limit:
        rows += await _crm_get("crm_dm_messages", [
            *base, ("sent_at", f"lt.{at}"), ("sent_at", f"gte.{since}"),
            ("limit", str(limit - len(rows)))])
    return rows


async def crm_dm_since(since: str) -> tuple[list[dict[str, Any]], bool]:
    """Archived DM messages (no text) sent at/after ``since`` (ISO), newest first by
    ``(sent_at, id)`` – a time keyset: the archive is backfilled, so an older
    message may carry a higher id. At most ``_CRM_DM_SCAN_MAX`` rows; returns
    ``(rows, truncated)``: truncated = messages as old as the last row or older
    were left unread."""
    out: list[dict[str, Any]] = []
    cursor: tuple[str, int] | None = None
    while True:
        page = min(_CRM_PAGE, _CRM_DM_SCAN_MAX - len(out))
        if page <= 0:
            # At the cap: one probe row tells «more left» from «exactly the cap».
            return out, bool(await _crm_dm_older(since, cursor, 1))
        rows = await _crm_dm_older(since, cursor, page)
        out += rows
        if len(rows) < page:
            return out, False
        last = rows[-1]
        if last.get("sent_at") is None or last.get("id") is None:
            return out, False
        cursor = (str(last["sent_at"]), int(last["id"]))


_CRM_PAYMENT_COLS = "id,order_id,kind,amount_minor,currency,paid_at,method,reverses_payment_id"


async def crm_waitlist_rows(ids: Sequence[str]) -> list[dict[str, Any]]:
    """Waitlist rows by id (``in.()`` chunks); ``ids`` must be valid uuids."""
    key, select = _CRM_SNAPSHOT_COLS["crm_waitlist"]
    out: list[dict[str, Any]] = []
    uniq = sorted(set(ids))
    for i in range(0, len(uniq), _CRM_CHUNK):
        out += await _crm_get("crm_waitlist", {
            "select": select, key: f"in.({','.join(uniq[i:i + _CRM_CHUNK])})"})
    return out


async def crm_dm_page(tg_ids: Sequence[int], *, limit: int,
                          before_at: str | None = None, before_id: int | None = None,
                          ) -> list[dict[str, Any]]:
    """One timeline page of the archived DM messages of the given chats, newest
    first by ``(sent_at, id)``: strictly before ``(before_at, before_id)`` when
    given (``before_id`` None = every message at ``before_at`` is already past)."""
    if not tg_ids or limit <= 0:
        return []
    chats = f"in.({','.join(str(int(t)) for t in sorted(set(tg_ids)))})"
    base = {"select": "id," + _CRM_DM_COLS, "chat_tg_id": chats,
            "order": "sent_at.desc,id.desc", "limit": str(limit)}
    if before_at is None:
        return await _crm_get("crm_dm_messages", base)
    rows: list[dict[str, Any]] = []
    if before_id is not None:
        rows = await _crm_get("crm_dm_messages", {
            **base, "sent_at": f"eq.{before_at}", "id": f"lt.{int(before_id)}"})
    if len(rows) < limit:
        rows += await _crm_get("crm_dm_messages", {
            **base, "sent_at": f"lt.{before_at}", "limit": str(limit - len(rows))})
    return rows


_CRM_EVENT_COLS = ("id,person_id,kind,actor,actor_kind,body,payload,channel,"
                       "ref_chat_tg_id,ref_msg_id,source_key,created_at")


async def crm_events_page(person_ids: Sequence[str], *, limit: int,
                              kinds: Sequence[str] | None = None,
                              not_kinds: Sequence[str] = (),
                              before_at: str | None = None, before_id: int | None = None,
                              ) -> list[dict[str, Any]]:
    """One timeline page of the CRM journal (``crm_events``) of the
    given people (a root and everyone merged into it), newest first by
    ``(created_at, id)``. With ``before_at``: strictly before
    ``(before_at, before_id)``; ``before_id`` None = every event AT
    ``before_at`` is still on the page (the cursor is a fact or a DM message,
    whose keys sort after an event's). ``kinds`` (None = any) and
    ``not_kinds`` filter the kind. ``person_ids`` must be valid uuids."""
    if not person_ids or limit <= 0 or (kinds is not None and not kinds):
        return []
    base = {"select": _CRM_EVENT_COLS,
            "person_id": f"in.({','.join(sorted(set(person_ids)))})",
            "order": "created_at.desc,id.desc", "limit": str(limit)}
    if kinds is not None:
        base["kind"] = f"in.({','.join(sorted(set(kinds)))})"
    elif not_kinds:
        base["kind"] = f"not.in.({','.join(sorted(set(not_kinds)))})"
    if before_at is None:
        return await _crm_get("crm_events", base)
    if before_id is None:
        return await _crm_get("crm_events", {**base, "created_at": f"lte.{before_at}"})
    rows = await _crm_get("crm_events", {
        **base, "created_at": f"eq.{before_at}", "id": f"lt.{int(before_id)}"})
    if len(rows) < limit:
        rows += await _crm_get("crm_events", {
            **base, "created_at": f"lt.{before_at}", "limit": str(limit - len(rows))})
    return rows


async def crm_agent_id(name: str) -> int | None:
    """The registry id of the agent called ``name`` (``crm_agents``), or
    None: the key the journal's ``agent_id`` stamp points at."""
    rows = await _crm_get("crm_agents", {
        "select": "id", "name": f"eq.{name}", "limit": "1"})
    raw = rows[0].get("id") if rows else None
    return int(raw) if isinstance(raw, int) else None


async def crm_agent_actions(agent_id: int, *, kinds: Sequence[str], limit: int
                                ) -> list[dict[str, Any]]:
    """The newest ``limit`` journal rows (``crm_events``) stamped with
    ``agent_id`` (an agent key's own rows) of the given ``kinds``, newest first by
    ``(created_at, id)``. No ``body``: the text of a note is never read here."""
    if limit <= 0 or not kinds:
        return []
    return await _crm_get("crm_events", {
        "select": "id,person_id,kind,actor,actor_kind,payload,created_at",
        "agent_id": f"eq.{int(agent_id)}", "actor_kind": "eq.agent",
        "kind": f"in.({','.join(sorted(set(kinds)))})",
        "order": "created_at.desc,id.desc", "limit": str(limit)})


async def crm_people_merge_rows(ids: Sequence[str]) -> list[dict[str, Any]]:
    """``[{id, display_name, merged_into}]`` of the given people (``in.()`` chunks);
    ``ids`` must be valid uuids. A person that does not exist has no row."""
    uniq = sorted(set(ids))
    outs = await crm_gather(*(
        _crm_get("crm_people", {"select": "id,display_name,merged_into",
                                    "id": f"in.({','.join(uniq[i:i + _CRM_CHUNK])})"})
        for i in range(0, len(uniq), _CRM_CHUNK)))
    return [r for out in outs for r in out]


async def crm_status_events_near(person_ids: Sequence[str], *, since: str, until: str,
                                     limit: int) -> list[dict[str, Any]]:
    """The ``status_changed`` journal events of the given people created in
    ``[since, until]`` (ISO timestamps), oldest first, at most ``limit``: the
    candidates for the decision an application's status stamp records.
    ``person_ids`` must be valid uuids."""
    if not person_ids or limit <= 0:
        return []
    return await _crm_get("crm_events", [
        ("select", _CRM_EVENT_COLS),
        ("person_id", f"in.({','.join(sorted(set(person_ids)))})"),
        ("kind", "eq.status_changed"), ("created_at", f"gte.{since}"),
        ("created_at", f"lte.{until}"), ("order", "created_at.asc,id.asc"),
        ("limit", str(limit))])


async def crm_events_by_source_key(person_ids: Sequence[str],
                                       keys: Sequence[str]) -> list[dict[str, Any]]:
    """The journal events of the given people with one of the ``source_key``
    values (a resync's ``resync:<application>:<decision time>``). ``keys`` are
    built by the caller from uuids and digits only."""
    if not person_ids or not keys:
        return []
    return await _crm_get("crm_events", {
        "select": _CRM_EVENT_COLS,
        "person_id": f"in.({','.join(sorted(set(person_ids)))})",
        "source_key": f"in.({','.join(sorted(set(keys)))})", "order": "id.asc"})


async def crm_payments(order_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Manual ledger payments of the given orders; ``order_ids`` must be
    valid uuids. No note, no idempotency key, no recorder."""
    if not order_ids:
        return []
    return await _crm_get("crm_order_payments", {
        "select": _CRM_PAYMENT_COLS,
        "order_id": f"in.({','.join(sorted(set(order_ids)))})", "order": "paid_at.asc,id.asc"})


_CRM_DM_MSG_COLS = "msg_id,author,text,media_kind,sent_at"


async def insert_crm_dm_messages(rows: list[dict[str, Any]]) -> int:
    """Append DM messages to ``crm_dm_messages``; duplicates are ignored.

    Idempotent: ``on_conflict=(chat_tg_id,msg_id)`` + ``resolution=ignore-duplicates``,
    so a replayed batch writes nothing. Rows are immutable (no update path). The
    message texts are never logged (the error is sanitized to the table + status).

    Args:
        rows: Already validated rows, every one with the SAME keys (a PostgREST bulk
            insert): chat_tg_id, msg_id, author, text, media_kind, sent_at, forwarded.

    Returns:
        How many rows were sent (inserted or ignored as duplicates).
    """
    if not rows:
        return 0
    async with http_pool.acquire(30.0) as client:
        url = _rest_url("crm_dm_messages")
        params = {"on_conflict": "chat_tg_id,msg_id"}
        headers = _headers(prefer="resolution=ignore-duplicates,return=minimal")
        resp = await client.post(url, params=params, json=rows, headers=headers)
        try:
            _raise_for_status_sanitized(resp, "crm_dm_messages")
        except DatabaseRequestError as exc:
            if "forwarded" not in rows[0] or exc.code not in _MISSING_COLUMN_CODES:
                raise
            # An older schema (or stale PostgREST metadata) still accepts the archive batch.
            logger.warning("crm dm archive: forwarded column unavailable, "
                           "saved without it, rows=%d", len(rows))
            legacy = [{k: v for k, v in row.items() if k != "forwarded"} for row in rows]
            resp = await client.post(url, params=params, json=legacy, headers=headers)
            _raise_for_status_sanitized(resp, "crm_dm_messages")
    return len(rows)


async def upsert_crm_dm_chat_status(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Upsert per-chat archive verdicts through ``crm_dm_chat_status_upsert``.

    The function keeps the status forward in time (an older ``checked_at`` is
    ignored, a later 'covered' overrides 'no_dialog', never the other way).

    Args:
        rows: Already validated ``{tg_id, status, covered_through?, checked_at?}``.

    Returns:
        ``{"applied": n, "ignored": m}``.
    """
    if not rows:
        return {"applied": 0, "ignored": 0}
    out = await _crm_ledger_rpc("crm_dm_chat_status_upsert", {"p_rows": rows})
    return {"applied": int(out.get("applied") or 0), "ignored": int(out.get("ignored") or 0)}


async def crm_dm_chat_page(tg_id: int, limit: int,
                               before_msg_id: int | None = None) -> list[dict[str, Any]]:
    """One lead's archived DM messages, newest first (cursor = msg_id).

    Args:
        tg_id: The lead's Telegram id (= the private chat id).
        limit: Page size (the caller caps it).
        before_msg_id: Only messages with a smaller msg_id (the next older page).

    Returns:
        Rows with msg_id, author, text, media_kind, sent_at.
    """
    params: dict[str, str] = {"chat_tg_id": f"eq.{int(tg_id)}",
                              "select": _CRM_DM_MSG_COLS,
                              "order": "msg_id.desc", "limit": str(int(limit))}
    if before_msg_id is not None:
        params["msg_id"] = f"lt.{int(before_msg_id)}"
    async with http_pool.acquire(15.0) as client:
        resp = await client.get(_rest_url("crm_dm_messages"), params=params,
                                headers=_headers())
        _raise_for_status_sanitized(resp, "crm_dm_messages")
        rows = resp.json() if resp.content else []
    return rows if isinstance(rows, list) else []
