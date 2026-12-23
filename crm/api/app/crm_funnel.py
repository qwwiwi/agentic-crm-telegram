"""CRM — the ordered sales funnel (pure, no I/O).

ONE rule for every lead view (list, card, filter, facets):
every PERSON who left an application is in exactly one stage, so the stage counts
add up to the number of people («Анкет»). The stage is COMPUTED on read from the
lead rows of ``crm_leads.build_leads`` — it is never stored.

Stages in funnel order::

    form      Анкета       applied, never wrote in the DM (we never write first)
    new       Новый        wrote, the founder has not answered yet
    talk      В работе     dialog going, no terms yet
    terms     Условия      the founder's message with the format / price
    awaiting  Ждём оплату  an order without money, an invoice, a dated promise
    partial   Предоплата   part paid (a refusal after a prepayment stays here)
    paid      Оплатил      full price received; gift access is its own sub-count
    cancel    Отмена       the founder's / AI's closed status (declined,
                           no_response, postponed) + reason
    refund    Возврат      a refunded order and no money held

Precedence (first match wins) per row: the payment state first (refund / paid /
gift / partial, already final over all the lead's orders and membership in
``lead_pay_state``: a refund + a newer paid order is «Оплатил»), then the closed
status, then awaiting > terms > talk > new > form.

People: applications are grouped by ``tg_id``; an application
without a Telegram id joins the one person whose applications carry the same
normalized e-mail (else it is its own person, keyed by the e-mail). An orphan
order (no application) whose ``bind_tg`` is a person's tg_id belongs to that
person (its payment state counts). The other orphan orders group by bind_tg,
else e-mail, else the order: a group holding money (paid /
gift / part-paid) is a CLIENT person without an application (``person_apps`` 0)
in the stage sum — an e-mail never merges it into an applicant; the rest is
«Без анкеты» (deduped the same way) and never in the stage sum. The person's
stage is the best-ranked stage among their rows; their «primary» row (shown in
the list) is the application behind it, newest first among equals (a client:
the order behind the stage).

Webinar registrants without an application and without an order (rows
of ``crm_leads.registration_rows``) are OUTSIDE the people / stage sum and
«Без анкеты»: each is its own primary row with ``funnel_stage`` «registered»
(«Регистрация МК»), counted apart in ``registered`` — the «Анкета» tile and every
existing counter stay the same.

There is no stored «chose a format» signal: stage 4
comes only from facts (order / invoice / a dated promise). What the rule cannot
prove is reported per lead in ``funnel_gaps`` instead of guessed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from app import crm_money

STAGES: tuple[str, ...] = ("form", "new", "talk", "terms", "awaiting", "partial",
                           "paid", "cancel", "refund")
# Person merge: the best-ranked row stage wins (payment facts first, then the
# closed status, then the dialog). Gift (comp) ranks below a real payment.
_RANK: tuple[str, ...] = ("paid", "gift", "partial", "refund", "cancel", "awaiting",
                          "terms", "talk", "new", "form")
CLOSED_STATUSES: tuple[str, ...] = ("declined", "no_response", "postponed")
CANCEL_REASONS: tuple[str, ...] = ("price", "not_now", "wrong_product", "installments",
                                   "no_business", "other")
NO_REASON = "none"  # a closed status without a reason: «не указана», never «другое»
AWAITING_SOURCES: tuple[str, ...] = (crm_money.AWAITING_ORDER,
                                     crm_money.AWAITING_INVOICE,
                                     crm_money.AWAITING_PROMISED)
# «Горячий» is a flag, shown only after qualification.
HOT_STAGES: frozenset[str] = frozenset(("terms", "awaiting"))
# Gaps: what the rule could not prove for this lead (shown, never guessed).
GAP_NO_DIALOG = "no_dialog_state"      # wrote, but who answered is unknown
GAP_FOUNDER_FIRST = "founder_first"    # a founder message, no lead message seen
GAP_ORDER_ABANDONED = "order_abandoned"  # a cancelled / expired / failed order only
GAP_STALE_PROMISE = "stale_promise"    # the promised date passed long ago
GAP_STALE_ORDER = "stale_order"        # an unpaid order sits for weeks
GAP_NO_REASON = "no_reason"            # closed without a reason
GAPS: tuple[str, ...] = (GAP_NO_DIALOG, GAP_FOUNDER_FIRST, GAP_ORDER_ABANDONED,
                         GAP_STALE_PROMISE, GAP_STALE_ORDER, GAP_NO_REASON)
STALE_PROMISE_DAYS = 7
STALE_ORDER_DAYS = 14
_ABANDONED = frozenset(("cancelled", "expired", "failed"))
# Filter values of ``funnel=`` (primary rows only, except no_application).
# «registered»: a webinar registrant without an application / order (outside
# the stage sum, see the module doc).
REGISTERED = "registered"
# «people»: «all» without those registrants — exactly the people the «Анкет»
# tile counts (``people``).
PEOPLE = "people"
FILTERS: tuple[str, ...] = ("all", PEOPLE, *STAGES, "hot", "gift", "repeat", "gap",
                            "no_application", REGISTERED)


def _is_registration(row: dict[str, Any]) -> bool:
    return (not row.get("application_id") and not row.get("order_id")
            and bool(row.get("webinar_registration_id")))


def _ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _closed(row: dict[str, Any]) -> str | None:
    status = row.get("lead_status")
    return status if status in CLOSED_STATUSES else None


def row_stage(row: dict[str, Any], now: datetime) -> tuple[str, dict[str, Any], list[str]]:
    """(rank stage, sub, gaps) of ONE lead row; rank stage «gift» = stage «paid»."""
    pay = row.get("pay_state")
    gaps: list[str] = []
    statuses = set(row.get("order_statuses") or [])
    if pay == crm_money.PAY_REFUNDED:
        return "refund", {}, gaps
    if pay == crm_money.PAY_PAID:
        return "paid", {}, gaps
    if pay == crm_money.PAY_COMP:
        return "gift", {"gift": True}, gaps
    if pay == crm_money.PAY_PARTIAL:
        return "partial", {}, gaps
    status = _closed(row)
    if status is not None:
        reason = row.get("lead_status_reason")
        if reason not in CANCEL_REASONS:
            reason = NO_REASON
            gaps.append(GAP_NO_REASON)
        return "cancel", {"status": status, "reason": reason}, gaps
    if pay == crm_money.PAY_AWAITING:
        sources = [s for s in AWAITING_SOURCES if s in (row.get("awaiting_source") or [])]
        by = _ts(row.get("ai_pay_by"))
        if (crm_money.AWAITING_PROMISED in sources and by is not None
                and by < now - timedelta(days=STALE_PROMISE_DAYS)):
            gaps.append(GAP_STALE_PROMISE)
        placed = _ts(row.get("awaiting_order_at"))
        if (crm_money.AWAITING_ORDER in sources and placed is not None
                and placed < now - timedelta(days=STALE_ORDER_DAYS)):
            gaps.append(GAP_STALE_ORDER)
        return "awaiting", {"awaiting": sources}, gaps
    if statuses and statuses <= _ABANDONED:
        gaps.append(GAP_ORDER_ABANDONED)
    if row.get("terms_sent_at"):
        return "terms", {}, gaps
    wrote = bool(row.get("dm_contacted_at") or row.get("last_lead_msg_at"))
    replied = bool(row.get("last_founder_msg_at"))
    if wrote and replied:
        return "talk", {}, gaps
    if wrote:
        if row.get("last_sender") is None:
            gaps.append(GAP_NO_DIALOG)
        return "new", {}, gaps
    if replied:
        gaps.append(GAP_FOUNDER_FIRST)
        return "talk", {}, gaps
    return "form", {}, gaps


def _norm_email(value: Any) -> str:
    return str(value or "").strip().casefold()


def _tg(value: Any) -> str:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return ""
    return str(n) if n > 0 else ""


def group_people(rows: list[dict[str, Any]]
                 ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """(person key → their rows, orphan rows that are nobody's application).

    Application rows group by tg_id; a row without tg_id joins the ONE tg person
    whose applications share its e-mail, else it is keyed by the e-mail (an
    application always has one). Orphan orders join a person only by bind_tg (the
    stage never moves on an e-mail-only match — like the card's «возможные заказы»).
    """
    apps = [r for r in rows if r.get("application_id")]
    orphans = [r for r in rows if not r.get("application_id")]
    people: dict[str, list[dict[str, Any]]] = {}
    email_owner: dict[str, set[str]] = {}
    for r in apps:
        tg = _tg(r.get("tg_id"))
        if tg:
            key = f"tg:{tg}"
            people.setdefault(key, []).append(r)
            email = _norm_email(r.get("email"))
            if email:
                email_owner.setdefault(email, set()).add(key)
    for r in apps:
        if _tg(r.get("tg_id")):
            continue
        email = _norm_email(r.get("email"))
        owners = email_owner.get(email) or set()
        key = next(iter(owners)) if len(owners) == 1 else f"mail:{email or r['application_id']}"
        people.setdefault(key, []).append(r)
    rest: list[dict[str, Any]] = []
    for o in orphans:
        key = f"tg:{_tg(o.get('tg_id'))}" if _tg(o.get("tg_id")) else ""
        if key and key in people:
            people[key].append(o)
        else:
            rest.append(o)
    return people, rest


_HELD = (crm_money.PAY_PAID, crm_money.PAY_COMP, crm_money.PAY_PARTIAL)


def _orphan_key(row: dict[str, Any]) -> str:
    """One «Без анкеты» person: bound Telegram, else e-mail, else the order."""
    return (_tg(row.get("tg_id")) or _norm_email(row.get("email"))
            or str(row.get("order_id")))


def group_clients(orphans: list[dict[str, Any]]
                  ) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """(client key → orders, the rest) over the orphans ``group_people`` left.

    A group (``_orphan_key``) with any order holding money (paid / gift /
    part-paid) is a client person; its unpaid orders of the same key go with it.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for o in orphans:
        groups.setdefault(_orphan_key(o), []).append(o)
    clients = {f"order:{k}": g for k, g in groups.items()
               if any(o.get("pay_state") in _HELD for o in g)}
    rest = [o for o in orphans if f"order:{_orphan_key(o)}" not in clients]
    return clients, rest


def annotate(rows: list[dict[str, Any]], now: datetime | None = None) -> dict[str, Any]:
    """Add the funnel keys to every row IN PLACE; return the funnel facets.

    Row keys: ``funnel_stage`` (the PERSON's stage; null on «Без анкеты» rows),
    ``funnel_sub`` ({status, reason} | {awaiting: [...]} | {gift: true} | {}),
    ``funnel_gaps``, ``funnel_hot``, ``funnel_primary`` (the row the list shows for
    the person), ``person_apps`` (applications of the person: «анкета ×N»),
    ``funnel_no_application`` (an unpaid orphan order nobody applied for, deduped;
    a paid one is a client person: ``person_apps`` 0, its order row primary),
    ``funnel_pay_state`` / ``funnel_pay_via`` (the PERSON's money: the row behind
    the stage — an orphan order bound by tg_id included; see ``person_view``).
    """
    now = now or datetime.now(timezone.utc)
    registered = [r for r in rows if _is_registration(r)]
    for r in registered:
        r.update(funnel_stage=REGISTERED, funnel_sub={}, funnel_gaps=[],
                 funnel_hot=False, funnel_primary=True, person_apps=0,
                 funnel_no_application=False, funnel_pay_state=r.get("pay_state"),
                 funnel_pay_via=None)
    rows = [r for r in rows if not _is_registration(r)]
    people, orphans = group_people(rows)
    clients, orphans = group_clients(orphans)
    people = {**people, **clients}
    stages = {s: 0 for s in STAGES}
    by_status = {s: 0 for s in CLOSED_STATUSES}
    by_reason = {r: 0 for r in (*CANCEL_REASONS, NO_REASON)}
    awaiting = {s: 0 for s in AWAITING_SOURCES}
    gaps = {g: 0 for g in GAPS}
    gift = hot = ordered = repeat_people = repeat_apps = gap_people = 0
    for group in people.values():
        scored = [(r, *row_stage(r, now)) for r in group]
        best = min(scored, key=lambda x: (_RANK.index(x[1]),
                                          not x[0].get("application_id"),
                                          _neg_ts(x[0].get("updated_at"))))
        rank, sub = best[1], best[2]
        stage = "paid" if rank == "gift" else rank
        person_gaps = list(best[3])
        apps = [r for r in group if r.get("application_id")]
        primary = best[0] if best[0].get("application_id") or not apps else max(
            apps, key=lambda r: str(r.get("updated_at") or ""))
        n_apps = len(apps)
        is_hot = stage in HOT_STAGES and primary.get("ai_temp") == "hot"
        for r in group:
            r.update(funnel_stage=stage, funnel_sub=sub, funnel_gaps=person_gaps,
                     funnel_hot=is_hot, funnel_primary=r is primary,
                     person_apps=n_apps, funnel_no_application=False,
                     funnel_pay_state=best[0].get("pay_state"),
                     funnel_pay_via=best[0].get("pay_via"))
            if not r.get("application_id"):
                # the ORDER's own stage
                o_rank = row_stage(r, now)[0]
                r["funnel_order_stage"] = "paid" if o_rank == "gift" else o_rank
        stages[stage] += 1
        gift += rank == "gift"
        hot += is_hot
        ordered += any(r.get("order_statuses") for r in group)
        if n_apps > 1:
            repeat_people += 1
            repeat_apps += n_apps - 1
        if stage == "cancel":
            by_status[sub["status"]] += 1
            by_reason[sub["reason"]] += 1
        if stage == "awaiting":
            for s in sub.get("awaiting") or []:
                awaiting[s] += 1
        for g in person_gaps:
            gaps[g] += 1
        gap_people += bool(person_gaps)
    seen: set[str] = set()
    no_app = 0
    for o in orphans:
        key = _orphan_key(o)
        first = key not in seen
        seen.add(key)
        no_app += first
        rank, sub, row_gaps = row_stage(o, now)
        o.update(funnel_stage=None, funnel_sub=sub, funnel_gaps=row_gaps,
                 funnel_hot=False, funnel_primary=False, person_apps=0,
                 funnel_no_application=first, funnel_order_stage=(
                     "paid" if rank == "gift" else rank))
    return {"people": len(people), "applications": sum(
                1 for r in rows if r.get("application_id")),
            "stages": stages, "hot": hot, "orders": ordered,
            "paid_without_gift": stages["paid"] - gift, "gift": gift,
            "awaiting": awaiting, "cancel": {"status": by_status, "reason": by_reason},
            "gaps": gaps, "gap_people": gap_people,
            "repeat": {"people": repeat_people, "applications": repeat_apps},
            "no_application": no_app, "clients_without_application": len(clients),
            REGISTERED: len(registered)}


def _neg_ts(value: Any) -> float:
    ts = _ts(value)
    return -ts.timestamp() if ts else 0.0


def person_view(row: dict[str, Any]) -> dict[str, Any]:
    """The row as the PERSON: their money (``funnel_pay_state`` / ``funnel_pay_via``)
    over the primary row's own, so ``pay=`` / ``state=`` next to ``funnel=`` judge
    the same person the stage does (a paid orphan order bound by tg_id included).
    Rows outside a person («Без анкеты», not annotated) are returned as they are."""
    if "funnel_pay_state" not in row:
        return row
    return {**row, "pay_state": row["funnel_pay_state"], "pay_via": row["funnel_pay_via"]}


def matches(row: dict[str, Any], key: str) -> bool:
    """The ``funnel=`` filter: people (primary rows) by stage / flag; or «Без анкеты»."""
    if key == "no_application":
        return bool(row.get("funnel_no_application"))
    if not row.get("funnel_primary"):
        return False
    if key == "all":
        return True
    if key == PEOPLE:
        return row.get("funnel_stage") != REGISTERED
    if key == "hot":
        return bool(row.get("funnel_hot"))
    if key == "gift":
        return bool((row.get("funnel_sub") or {}).get("gift"))
    if key == "repeat":
        return int(row.get("person_apps") or 0) > 1
    if key == "gap":
        return bool(row.get("funnel_gaps"))
    return row.get("funnel_stage") == key
