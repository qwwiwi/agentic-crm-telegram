"""People covered by someone else's order (``crm_order_members``), read side.

One order may cover several people (a team bought by one person): each of them is a
member of that order and counts as «bought» without money of their own.
"""

from __future__ import annotations

from typing import Any

from app import crm_money, db
from app.crm_common import is_entitled, is_main

PAY_VIA_MEMBER = "member"


def _tg(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        tg = int(value)
    except (TypeError, ValueError):
        return None
    return tg if tg > 0 else None


def _mail(value: Any) -> str:
    return str(value or "").strip().lower()


def _member_of(order: dict[str, Any], buyer_name: Any) -> dict[str, Any]:
    return {"order_id": str(order.get("id")),
            "buyer_application_id": (str(order["application_id"])
                                     if order.get("application_id") else None),
            "buyer_name": buyer_name,
            "pay_state": crm_money.pay_state(order)}


def link_members(apps: list[dict[str, Any]], orders: list[dict[str, Any]],
                 members: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """{application id → member_of} over the list rows (pure, no DB).

    A member row counts only while its order is in ``orders`` (the main stream, not a
    team account) AND entitled. An application is never a member of its own order.
    Several matches → the newest entitled order wins.
    """
    if not members:
        return {}
    by_id = {str(o.get("id")): o for o in orders}
    apps_by_id = {str(a.get("id")): a for a in apps}
    live = [m for m in members if not m.get("removed_at")
            and is_entitled(by_id.get(str(m.get("order_id"))))
            and is_main(by_id[str(m.get("order_id"))])]
    if not live:
        return {}
    by_app: dict[str, list[dict[str, Any]]] = {}
    by_tg: dict[int, list[dict[str, Any]]] = {}
    by_mail: dict[str, list[dict[str, Any]]] = {}
    for m in live:
        if m.get("application_id"):
            by_app.setdefault(str(m["application_id"]), []).append(m)
        if _tg(m.get("tg_id")) is not None:
            by_tg.setdefault(_tg(m.get("tg_id")), []).append(m)  # type: ignore[arg-type]
        if _mail(m.get("email")):
            by_mail.setdefault(_mail(m.get("email")), []).append(m)
    out: dict[str, dict[str, Any]] = {}
    for a in apps:
        aid = str(a.get("id"))
        hits = (by_app.get(aid, []) + by_tg.get(_tg(a.get("tg_id")) or -1, [])
                + by_mail.get(_mail(a.get("email")) or "\x00", []))
        cand = [by_id[str(m.get("order_id"))] for m in hits]
        cand = [o for o in cand if str(o.get("application_id") or "") != aid]
        best = db.crm_newest_entitled(cand)
        if best is None:
            continue
        buyer = apps_by_id.get(str(best.get("application_id") or ""))
        out[aid] = _member_of(best, (buyer or {}).get("name") or best.get("name"))
    return out
