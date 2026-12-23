"""CRM — lead tags, keyed by Telegram id.

Two writers, one table (``crm_lead_tags``):

  * an optional auto-tagging job replaces the AUTO tags of the
    kinds it computed — ``crm_lead_tags_replace_auto``, one tg id or a batch
    of up to ``BATCH_MAX``, one transaction; MANUAL tags are never touched;
  * the founder adds / removes one MANUAL tag through the API —
    ``crm_lead_tag_manual`` (a manual add of an existing auto tag makes it
    manual, so it survives every later auto replace).

A tag is a short label, never contact data: lower-cased, whitespace collapsed,
letters / digits / ``_ - . +`` / space, at most ``TAG_MAX`` chars, no ``@`` and
fewer than 7 digits (an e-mail or a phone is rejected; the table checks the same,
``crm_lead_tag_ok``). One exception to the digit rule: a webinar source
tag ``webinar_YYYYMMDD`` / ``webinar_YYYY-MM-DD`` whose digits form a real date in
2024..2030.
The list / card read the tags best-effort and bounded by ``READ_TIMEOUT``: only
the tg ids of the returned page, the filter by an indexed tag lookup, the facets
by one aggregate RPC. A missing table (schema not installed yet), a failed or a slow
read answers «no tags», never a broken list.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Iterable
from datetime import date
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app import db

logger = logging.getLogger(__name__)

KINDS = ("pain", "source", "stage", "status", "temp", "custom")
Kind = Literal["pain", "source", "stage", "status", "temp", "custom"]
TAG_MAX = 48
TAGS_PER_LEAD_MAX = 50
BATCH_MAX = 200
TG_MAX = 1 << 53
_TAG_RE = re.compile(r"[\w .+\-]+")
_DIGITS_MAX = 6
# webinar_YYYYMMDD or webinar_YYYY-MM-DD (both dashes or none); mirrored in crm_lead_tag_ok.
_WEBINAR_DATE_RE = re.compile(r"webinar_([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})")
_WEBINAR_YEARS = (2024, 2030)
# The list / card tag reads are optional: never hold the response longer.
READ_TIMEOUT = 3.0
_SET_BY_RE = re.compile(r"[a-z0-9_.:\-]{1,40}")
# List / card chip: the row's tags without the audit columns.
_CHIP_KEYS = ("kind", "tag", "origin")


def _is_webinar_date(tag: str) -> bool:
    """``webinar_YYYYMMDD`` / ``webinar_YYYY-MM-DD`` with a real date in ``_WEBINAR_YEARS``."""
    m = _WEBINAR_DATE_RE.fullmatch(tag)
    if not m:
        return False
    try:
        day = date(int(m[1]), int(m[3]), int(m[4]))
    except ValueError:
        return False
    return _WEBINAR_YEARS[0] <= day.year <= _WEBINAR_YEARS[1]


def normalize_tag(value: str) -> str:
    """Trim, collapse whitespace, lower-case; ValueError (without the value) if bad."""
    tag = " ".join(value.split()).lower()
    if not tag:
        raise ValueError("tag is empty")
    if len(tag) > TAG_MAX:
        raise ValueError(f"tag is longer than {TAG_MAX} characters")
    if "@" in tag or (sum(c.isdigit() for c in tag) > _DIGITS_MAX
                      and not _is_webinar_date(tag)):
        raise ValueError("tag looks like contact data (e-mail / phone)")
    if not _TAG_RE.fullmatch(tag):
        raise ValueError("tag has characters outside letters, digits, space, _ - . +")
    return tag


class _Strict(BaseModel):
    # An unknown field is an error, never silently dropped.
    model_config = ConfigDict(extra="forbid")


class TagIn(_Strict):
    kind: Kind
    tag: str = Field(max_length=TAG_MAX * 4)

    @field_validator("tag")
    @classmethod
    def _tag(cls, value: str) -> str:
        return normalize_tag(value)


class AutoItem(_Strict):
    """One lead of an auto replace: the AUTO tags of ``kinds`` become ``tags``.

    ``tags`` is REQUIRED: clearing the auto tags of ``kinds`` is an explicit ``[]``.
    """

    tg_id: int = Field(gt=0, lt=TG_MAX)
    kinds: list[Kind] = Field(min_length=1, max_length=len(KINDS) * 2)
    tags: list[TagIn] = Field(max_length=TAGS_PER_LEAD_MAX)

    @model_validator(mode="after")
    def _consistent(self) -> AutoItem:
        self.kinds = list(dict.fromkeys(self.kinds))
        if any(t.kind not in self.kinds for t in self.tags):
            raise ValueError("every tag kind must be listed in kinds")
        seen: dict[tuple[str, str], TagIn] = {}
        for t in self.tags:
            seen.setdefault((t.kind, t.tag), t)
        self.tags = list(seen.values())
        return self


def _set_by(value: str) -> str:
    if not _SET_BY_RE.fullmatch(value):
        raise ValueError("set_by: 1-40 chars of a-z 0-9 _ . : -")
    return value


class AutoRequest(AutoItem):
    # Who computed the tags (audit only): the enricher's name.
    set_by: str = "enricher"

    @field_validator("set_by")
    @classmethod
    def _check_set_by(cls, value: str) -> str:
        return _set_by(value)


class AutoBatchRequest(_Strict):
    items: list[AutoItem] = Field(min_length=1, max_length=BATCH_MAX)
    set_by: str = "enricher"

    @field_validator("set_by")
    @classmethod
    def _check_set_by(cls, value: str) -> str:
        return _set_by(value)

    @model_validator(mode="after")
    def _unique(self) -> AutoBatchRequest:
        if len({i.tg_id for i in self.items}) != len(self.items):
            raise ValueError("tg_id must be unique within a batch")
        return self


class ManualRequest(TagIn):
    tg_id: int = Field(gt=0, lt=TG_MAX)
    action: Literal["add", "remove"]
    # Trusted from the single key-holding caller.
    # REQUIRED: every founder decision is attributed to an operator.
    actor_tg: int = Field(gt=0, lt=TG_MAX)


def _rpc_items(items: Iterable[AutoItem]) -> list[dict[str, Any]]:
    return [{"tg_id": i.tg_id, "kinds": list(i.kinds),
             "tags": [{"kind": t.kind, "tag": t.tag} for t in i.tags]} for i in items]


async def replace_auto(items: list[AutoItem], set_by: str) -> dict[str, Any]:
    """Replace the AUTO tags of the listed kinds for every item (one transaction).

    Returns:
        ``{"deleted": n, "upserted": n, "tags": [<rows of these tg ids>]}``.
    """
    return await db.crm_lead_tags_replace_auto(_rpc_items(items), set_by)


async def manual(req: ManualRequest) -> dict[str, Any]:
    """Add / remove one MANUAL tag. Returns ``{"changed": bool, "tags": [...]}``."""
    return await db.crm_lead_tag_manual(
        tg_id=req.tg_id, kind=req.kind, tag=req.tag, action=req.action,
        set_by=f"owner:{req.actor_tg}")


def tg_or_none(value: Any) -> int | None:
    """A usable Telegram id (0 < tg < 2**53) or None."""
    try:
        tg = int(value)
    except (TypeError, ValueError):
        return None
    return tg if 0 < tg < TG_MAX else None


def group(rows: Iterable[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    """tg_id → its tag rows, each list sorted by (kind, tag)."""
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        tg = tg_or_none(r.get("tg_id"))
        if tg is not None:
            out.setdefault(tg, []).append(r)
    for tags in out.values():
        tags.sort(key=lambda t: (str(t.get("kind")), str(t.get("tag"))))
    return out


_T = TypeVar("_T")


async def _optional(read: Awaitable[_T], fallback: _T, what: str) -> _T:
    """Await ``read`` within ``READ_TIMEOUT``; ``fallback`` on a timeout / error."""
    try:
        return await asyncio.wait_for(read, READ_TIMEOUT)
    except TimeoutError:
        logger.warning("crm lead tags %s timed out", what)
    except Exception:  # noqa: BLE001 — tags never break the lead list / card
        logger.warning("crm lead tags %s failed", what, exc_info=True)
    return fallback


def tg_ids_of(leads: Iterable[dict[str, Any]]) -> list[int]:
    """The usable tg ids of the rows, one per row (a repeat stays a repeat)."""
    return [tg for tg in (tg_or_none(r.get("tg_id")) for r in leads) if tg is not None]


async def load(tg_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Best-effort tags of the given tg ids (a list page / a card): {} on any error."""
    if not tg_ids:
        return {}
    return group(await _optional(db.crm_lead_tags(sorted(set(tg_ids))), [], "read"))


async def tagged_tg_ids(kind: str | None, tag: str) -> set[int]:
    """Best-effort tg ids carrying the tag (the list filter): empty on any error."""
    rows = await _optional(db.crm_lead_tag_tg_ids(kind=kind, tag=tag), [], "filter")
    return {tg for tg in (tg_or_none(r.get("tg_id")) for r in rows) if tg is not None}


async def facets(tg_ids: list[int]) -> list[dict[str, Any]]:
    """Best-effort [{kind, tag, count}] over the list's rows (one per tg id given)."""
    if not tg_ids:
        return []
    return await _optional(db.crm_lead_tags_facets(tg_ids), [], "facets")


def chips(tags: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{k: t.get(k) for k in _CHIP_KEYS} for t in tags or ()]


def attach(leads: list[dict[str, Any]], by_tg: dict[int, list[dict[str, Any]]]) -> None:
    """Set ``tags`` (chips) on every lead row from its tg_id (none → [])."""
    for lead in leads:
        tg = tg_or_none(lead.get("tg_id"))
        lead["tags"] = chips(by_tg.get(tg)) if tg is not None else []


def parse_filter(raw: str) -> tuple[str | None, str]:
    """``tag`` or ``kind:tag`` → (kind | None, normalized tag); ValueError if bad."""
    kind, sep, tag = raw.partition(":")
    if not sep:
        return None, normalize_tag(raw)
    if kind.strip() not in KINDS:
        raise ValueError("unknown tag kind")
    return kind.strip(), normalize_tag(tag)


def matches(lead: dict[str, Any], tg_ids: set[int]) -> bool:
    """The row's tg_id is one of ``tg_ids`` (from ``tagged_tg_ids``)."""
    return tg_or_none(lead.get("tg_id")) in tg_ids
