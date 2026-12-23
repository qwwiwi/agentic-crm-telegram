"""Lead rows: applications + orders + webinar registrants merged into one list.

``build_leads`` is pure; ``_leads`` reads the tables. The funnel stage is added by
``crm_funnel.annotate``, the money by ``crm_money``, someone else's entitled order
by ``crm_members``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from app import crm_common, crm_members, crm_money, db
from app.config import settings

logger = logging.getLogger(__name__)

STAGES = ("applied", "tg_linked", "dm_contacted", "terms_sent", "order_created",
          "method_chosen", "paid")
_RANK = {s: i for i, s in enumerate(STAGES)}
# «paid» stage = the full price received or free access (comp, counted apart).
# A part-paid invoice is NOT paid: it stays «К оплате» (method_chosen) and
# is counted in ``pay.partial`` — one definition (crm_money).
_PAID_STAGE_STATES = (crm_money.PAY_PAID, crm_money.PAY_COMP)
_FORM_KEYS = ("role", "business", "task", "experience")
_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
# Where a lead row's person came from: application | webinar (an order bound to a
# webinar registrant's Telegram) | order (nobody's application / registration).
# ``lead_channel``: ONE source badge per row over the whole list — preorder | form
# (an application) | webinar (a registrant, with or without an order) | none (an
# order nobody applied / registered for).
ORIGIN_APPLICATION, ORIGIN_WEBINAR, ORIGIN_ORDER = "application", "webinar", "order"
# founder-confirmed closed-lead statuses (null = open) and their reasons.
LEAD_STATUSES = ("declined", "no_response", "postponed")
# Lead row keys of the closed-lead status, the same in every view.
_LEAD_STATUS_KEYS = ("lead_status", "lead_status_reason", "lead_status_note",
                     "lead_status_until", "lead_status_at", "lead_status_by",
                     "ai_status_suggest", "ai_status_reason")


def _norm_utm(raw: Any) -> dict[str, str]:
    """Normalise a utm jsonb to the 5 ``utm_*`` keys.

    Applications store ``utm_source``…; orders store ``source``… (no prefix).
    Both spellings are accepted; empty / non-string values are dropped.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key in _UTM_KEYS:
        value = raw.get(key)
        if value in (None, ""):
            value = raw.get(key.removeprefix("utm_"))
        if isinstance(value, (str, int, float)) and str(value).strip():
            out[key] = str(value).strip()[:200]
    return out


def _lead_utm(app: dict[str, Any] | None,
              orders: list[dict[str, Any]]) -> dict[str, str | None]:
    """The lead's UTM attribution (ONE rule).

    The application's ``utm`` wins as a WHOLE object (no per-key merge). Only when
    the application has no usable utm (absent / empty / not an object), the first
    order that carries one is used, in ``orders`` order: the stage order
    (``_best_order``) first, then the lead's other orders as stored. Order utm keys
    may be unprefixed (``source`` → ``utm_source``, see ``_norm_utm``). An orphan
    order (no application) uses its own utm. Independent of ``pay_state`` /
    ``awaiting_source``: a lead in «Ждут оплату» is attributed the same way.
    """
    utm = _norm_utm((app or {}).get("utm"))
    if not utm:
        for o in orders:
            utm = _norm_utm(o.get("utm"))
            if utm:
                break
    return {k: utm.get(k) for k in _UTM_KEYS}


def _order_stage(order: dict[str, Any]) -> str:
    state = crm_money.pay_state(order)
    if state in _PAID_STAGE_STATES:
        return "paid"
    if order.get("chosen_method") or state == crm_money.PAY_PARTIAL:
        return "method_chosen"
    return "order_created"


def _latest(*values: Any) -> str:
    """Max ISO timestamp among the non-empty values ('' when none)."""
    present = [str(v) for v in values if v]
    return max(present) if present else ""


def _order_ts(order: dict[str, Any]) -> str:
    return _latest(order.get("created_at"), order.get("updated_at"),
                   order.get("chosen_method_at"), order.get("paid_at"))


def _best_order(orders: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The furthest-stage order, newest first among equals."""
    if not orders:
        return None
    return max(orders, key=lambda o: (_RANK[_order_stage(o)], _order_ts(o)))


_HELD_STATES = (crm_money.PAY_PAID, crm_money.PAY_COMP,
                crm_money.PAY_PARTIAL)


def webinar_by_tg(registrations: list[dict[str, Any]] | None
                      ) -> dict[int, dict[str, Any]]:
    """Bound Telegram → that person's newest webinar registration."""
    out: dict[int, dict[str, Any]] = {}
    for r in registrations or []:
        tg = _tg_int(r.get("tg_id"))
        if not tg:
            continue
        cur = out.get(tg)
        if cur is None or str(r.get("created_at") or "") > str(cur.get("created_at") or ""):
            out[tg] = r
    return out


def _created(row: dict[str, Any]) -> str:
    return str(row.get("created_at") or "")


def _mail(value: Any) -> str:
    return str(value or "").strip().casefold()


@dataclass(frozen=True)
class RegistrationIndex:
    """Webinar registrations by bound Telegram and (unbound rows only) e-mail,
    each list newest first — built once per request, no per-row scan."""

    by_tg: dict[int, list[dict[str, Any]]]
    by_mail: dict[str, list[dict[str, Any]]]


def index_registrations(registrations: list[dict[str, Any]] | None) -> RegistrationIndex:
    by_tg: dict[int, list[dict[str, Any]]] = {}
    by_mail: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(registrations or [], key=_created, reverse=True):
        if tg := _tg_int(r.get("tg_id")):
            by_tg.setdefault(tg, []).append(r)
        elif mail := _mail(r.get("email")):
            by_mail.setdefault(mail, []).append(r)
    return RegistrationIndex(by_tg, by_mail)


def lead_registrations(row: dict[str, Any], orders: list[dict[str, Any]],
                       index: RegistrationIndex) -> list[dict[str, Any]]:
    """The webinar registrations of a lead row's person.

    Bound to the row's Telegram → the person's. Else an e-mail match (the row's
    e-mail + the e-mails of its orders not bound to another Telegram) only when
    the registration is bound to NO Telegram: one bound to another id is someone
    else's. Telegram matches first, each group newest first.
    """
    tg = _tg_int(row.get("tg_id")) or None
    mails = {_mail(row.get("email"))}
    mails |= {_mail(o.get("email")) for o in orders
              if (_tg_int(o.get("bind_tg")) or None) in (None, tg)}
    by_mail = sorted({id(r): r for m in mails - {""}
                      for r in index.by_mail.get(m, [])}.values(),
                     key=_created, reverse=True)
    return (index.by_tg.get(tg, []) if tg else []) + by_mail


def webinar_fields(registrations: list[dict[str, Any]]) -> dict[str, Any]:
    """``webinar_event`` (the first registration's) + ``webinar_events``
    (every distinct event, in the given order) — the event badge of any row; the
    row's ``lead_channel`` / ``origin`` are not touched."""
    events = list(dict.fromkeys(str(r["event"]) for r in registrations if r.get("event")))
    return {"webinar_event": events[0] if events else None,
            "webinar_events": events}


def attach_unlinked_orders(apps: list[dict[str, Any]],
                           orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Orders with ``application_id`` NULL attached to their person's application.

    READ-TIME only (CRM views): the stored order is never changed — the returned
    list holds a COPY with ``application_id`` filled for every attached order.
    An order without ``application_id`` is attached through the verified Telegram id,
    so one person is not two leads.

    Rule: ``bind_tg`` (the Telegram the bot verified) = the application's
    ``tg_id`` → the newest such application. An e-mail alone never links (anyone
    can type an address into a checkout form). No match (or an order already
    linked) → unchanged.
    """
    by_tg: dict[int, dict[str, Any]] = {}
    for a in apps:
        tg = _tg_int(a.get("tg_id"))
        if not a.get("id") or not tg:
            continue
        cur = by_tg.get(tg)
        if cur is None or str(a.get("created_at") or "") > str(cur.get("created_at") or ""):
            by_tg[tg] = a
    out: list[dict[str, Any]] = []
    for o in orders:
        tg = _tg_int(o.get("bind_tg"))
        # the main stream only: applications are main-stream rows, never another stream's order
        app = (by_tg.get(tg) if tg and not o.get("application_id")
               and crm_common.is_main(o) else None)
        out.append({**o, "application_id": str(app["id"])} if app else o)
    return out


def app_channel(app: dict[str, Any]) -> str:
    """The lead channel of an application row: preorder, else form."""
    return "preorder" if str(app.get("source") or "") == "preorder" else "form"


def build_leads(apps: list[dict[str, Any]],
                orders: list[dict[str, Any]],
                members: list[dict[str, Any]] | None = None,
                registrations: list[dict[str, Any]] | None = None,
                with_registrants: bool = False
                ) -> list[dict[str, Any]]:
    """Merge applications + main-stream orders into CRM lead rows (newest first).

    ``registrations`` (crm_registrations): an orphan order whose
    ``bind_tg`` is a registrant's ``tg_id`` is that registrant's (``origin``
    webinar, the registration's name / handle / utm fill the row like an
    application's would); an e-mail alone never links. Display only: the stage
    and the money are the order's own.

    ``members`` (active member rows): an application whose person is a
    member of an ENTITLED order in ``orders`` carries ``member_of`` (+
    ``member_of_order``); unless its own orders already hold money / comp, it
    inherits that order's pay state with ``pay_via: "member"`` — the STATE only:
    every amount / order column stays its own (no double-counted money) and the
    stage is unchanged.

    ``with_registrants`` (the lead list only): every webinar registrant who is
    nobody's application / order row (no shared tg_id, no shared e-mail) becomes a
    row of its own (``registration_rows``). Other callers keep the application +
    order rows only.
    """
    orders = attach_unlinked_orders(apps, orders)
    mk_by_tg = webinar_by_tg(registrations)
    mk_index = index_registrations(registrations)
    member_of = crm_members.link_members(apps, orders, members)
    by_app: dict[str, list[dict[str, Any]]] = {}
    orphans: list[dict[str, Any]] = []
    app_ids = {str(a.get("id")) for a in apps}
    for o in orders:
        aid = str(o.get("application_id") or "")
        if aid and aid in app_ids:
            by_app.setdefault(aid, []).append(o)
        else:
            orphans.append(o)

    leads: list[dict[str, Any]] = []
    for a in apps:
        aid = str(a.get("id"))
        best = _best_order(by_app.get(aid, []))
        stage = "applied"
        if a.get("tg_id"):
            stage = "tg_linked"
        if a.get("dm_contacted_at"):
            stage = "dm_contacted"
        if a.get("terms_sent_at"):
            stage = "terms_sent"
        if best is not None and _RANK[_order_stage(best)] > _RANK[stage]:
            stage = _order_stage(best)
        app_orders = by_app.get(aid, [])
        # ONE order behind every order / money column of the row (order_id, status,
        # tier, price, currency, method, paid / remaining / next part): the order
        # that holds the money (paid → comp → partial), else the stage order. The
        # STAGE alone comes from ``best`` (above).
        money = crm_money.pay_order(app_orders) or best
        o = money or {}
        ranked = ([best] if best else []) + [x for x in app_orders if x is not best]
        row = {
            "application_id": aid,
            "order_id": str(o["id"]) if o.get("id") else None,
            "name": a.get("name") or o.get("name"),
            "email": a.get("email") or o.get("email"),
            "phone": o.get("phone"),
            "tg_username": a.get("tg_username") or o.get("bind_username"),
            "tg_id": a.get("tg_id") or o.get("bind_tg"),
            "tier": o.get("tier"),
            "stage": stage,
            "updated_at": _latest(a.get("created_at"), a.get("tg_linked_at"),
                                  a.get("dm_contacted_at"), a.get("terms_sent_at"),
                                  a.get("last_dm_at"),
                                  *(_order_ts(x) for x in by_app.get(aid, []))),
            **_lead_utm(a, ranked),
            "referrer": a.get("referrer"),
            "chosen_method": o.get("chosen_method"),
            "amount_minor": o.get("amount_minor"),
            "created_at": a.get("created_at"),
            "terms_sent_at": a.get("terms_sent_at"),
            "last_dm_at": a.get("last_dm_at"),
            "ai_temp": a.get("ai_temp"),
            "ai_note": a.get("ai_note"),
            "currency": o.get("currency"),
            "manual_note": a.get("manual_note"),
            "manual_note_at": a.get("manual_note_at"),
            "ai_declined": a.get("ai_declined"),
            "telegram": a.get("telegram"),
            **{k: a.get(k) for k in _FORM_KEYS},
            "order_status": o.get("status"),
            **crm_money.money_fields(money),
            "pay_state": crm_money.lead_pay_state(app_orders, a),
            "ai_pay_later": a.get("ai_pay_later"),
            "ai_pay_by": a.get("ai_pay_by"),
            "ai_invoice_sent": a.get("ai_invoice_sent"),
            "ai_invoice_sent_at": a.get("ai_invoice_sent_at"),
            "awaiting_source": crm_money.awaiting_source(app_orders, a),
            **{k: a.get(k) for k in _LEAD_STATUS_KEYS},
            "lead_status_source": lead_status_source(a),
            # Funnel inputs (crm_funnel): the dialog state, the
            # founder's reopen and every order's status of the lead.
            **_funnel_inputs(a, app_orders),
            **_membership(member_of.get(aid), app_orders, a),
            "origin": ORIGIN_APPLICATION, "webinar_event": None,
            "webinar_registration_id": None,
            # Which form the application came from (preorder | ...).
            "app_source": a.get("source") or "preorder",
            "lead_channel": app_channel(a),
        }
        # The event badge of an applicant who also registered for a webinar:
        # origin / lead_channel stay the application's.
        row.update(webinar_fields(lead_registrations(row, app_orders, mk_index)))
        leads.append(row)
    for o in orphans:
        reg = mk_by_tg.get(_tg_int(o.get("bind_tg")) or 0)
        r = reg or {}
        row = {
            "application_id": None,
            "order_id": str(o.get("id") or ""),
            "name": o.get("name") or r.get("name"),
            "email": o.get("email"),
            "phone": o.get("phone") or r.get("phone"),
            "tg_username": o.get("bind_username") or r.get("tg_username"),
            "tg_id": o.get("bind_tg"),
            "tier": o.get("tier"),
            "stage": _order_stage(o),
            "updated_at": _order_ts(o),
            # A registrant's utm wins as a whole, like an application's.
            **_lead_utm(reg, [o]),
            "referrer": None,
            "chosen_method": o.get("chosen_method"),
            "amount_minor": o.get("amount_minor"),
            "created_at": o.get("created_at"),
            "terms_sent_at": None,
            "last_dm_at": None,
            "ai_temp": None,
            "ai_note": None,
            "currency": o.get("currency"),
            "manual_note": None,
            "manual_note_at": None,
            "ai_declined": None,
            "telegram": None,
            **{k: None for k in _FORM_KEYS},
            "order_status": o.get("status"),
            **crm_money.money_fields(o),
            "pay_state": crm_money.lead_pay_state([o], None),
            "ai_pay_later": None,
            "ai_pay_by": None,
            "ai_invoice_sent": None,
            "ai_invoice_sent_at": None,
            "awaiting_source": crm_money.awaiting_source([o], None),
            **{k: None for k in _LEAD_STATUS_KEYS},
            "lead_status_source": None,
            **_funnel_inputs(None, [o]),
            "pay_via": None, "member_of": None, "member_of_order": None,
            "origin": ORIGIN_WEBINAR if reg else ORIGIN_ORDER,
            "webinar_event": r.get("event"),
            "webinar_registration_id": str(r["id"]) if r.get("id") else None,
            "app_source": None,
            "lead_channel": "webinar" if reg else "none",
        }
        # Telegram first, so a webinar-origin row keeps its registration's event.
        row.update(webinar_fields(lead_registrations(row, [o], mk_index)))
        leads.append(row)
    if with_registrants:
        leads.extend(registration_rows(registrations, leads, apps, orders))
    leads.sort(key=lambda r: r["updated_at"] or "", reverse=True)
    return leads


def registration_rows(registrations: list[dict[str, Any]] | None,
                      rows: list[dict[str, Any]],
                      apps: list[dict[str, Any]] | None = None,
                      orders: list[dict[str, Any]] | None = None
                      ) -> list[dict[str, Any]]:
    """Lead rows for webinar registrants who are not in ``rows`` yet.

    Registrations are first grouped into PEOPLE: two registrations sharing a
    tg_id or an e-mail (case-folded) are one person, transitively (tg-only →
    tg+mail → mail-only is one person). A person is already a lead when ANY of
    their identifiers is on a row, on a source application or on ANY order
    (an order folded into an application row keeps its own e-mail / bind_tg
    off the row, so the raw orders are checked too) → no row. Otherwise ONE row,
    the person's newest registration. A registration with neither id is its
    own person.
    """
    regs = [r for r in registrations or [] if r.get("id")]
    if not regs:
        return []
    known: set[tuple[str, Any]] = set()
    for src, tg_key in ((rows, "tg_id"), (apps or [], "tg_id"), (orders or [], "bind_tg")):
        for x in src:
            known.update(_identity_keys(x.get(tg_key), x.get("email")))
    parent = list(range(len(regs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: dict[tuple[str, Any], int] = {}
    for i, r in enumerate(regs):
        for key in _identity_keys(r.get("tg_id"), r.get("email")):
            j = owner.setdefault(key, i)
            parent[find(i)] = find(j)
    people: dict[int, list[dict[str, Any]]] = {}
    for i, r in enumerate(regs):
        people.setdefault(find(i), []).append(r)
    out: list[dict[str, Any]] = []
    for group in people.values():
        keys = {k for r in group for k in _identity_keys(r.get("tg_id"), r.get("email"))}
        if keys & known:
            continue
        out.append(_registration_lead(max(group, key=_created), group))
    out.sort(key=_created, reverse=True)
    return out


def _identity_keys(tg: Any, email: Any) -> set[tuple[str, Any]]:
    """Person identifiers of a record: its tg_id and its case-folded e-mail."""
    keys: set[tuple[str, Any]] = set()
    if t := _tg_int(tg):
        keys.add(("tg", t))
    if m := str(email or "").strip().casefold():
        keys.add(("mail", m))
    return keys


def registrant_registrations(r: dict[str, Any], registrations: list[dict[str, Any]]
                             ) -> list[dict[str, Any]]:
    """The webinar registrations of registrant ``r``'s person — the
    ``lead_registrations`` rule over ``registrations`` (any superset of the person's
    group): bound to r's Telegram, else an e-mail of r / of those registrations
    only when the registration is bound to NO Telegram. ``r`` itself when it has
    neither id. The same result for the person's group and for every registration,
    so the list row and the card agree.
    """
    tg = _tg_int(r.get("tg_id"))
    bound = [{"email": x.get("email")} for x in registrations
             if tg and _tg_int(x.get("tg_id")) == tg]
    return lead_registrations(r, bound, index_registrations(registrations)) or [r]


def _registration_lead(r: dict[str, Any],
                       group: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One registrant row, shaped like an orphan order row without the order.

    ``group``: the registrations of this person (``webinar_events``, the
    ``registrant_registrations`` rule: one bound to another Telegram is not theirs).
    """
    stage = "applied"
    if r.get("tg_id"):
        stage = "tg_linked"
    if r.get("dm_contacted_at"):
        stage = "dm_contacted"
    return {
        "application_id": None, "order_id": None,
        "name": r.get("name"), "email": r.get("email"), "phone": r.get("phone"),
        "tg_username": r.get("tg_username"), "tg_id": r.get("tg_id"), "tier": None,
        "stage": stage,
        "updated_at": _latest(r.get("created_at"), r.get("tg_linked_at"),
                              r.get("dm_contacted_at")),
        **_lead_utm(r, []),
        "referrer": None, "chosen_method": None, "amount_minor": None,
        "created_at": r.get("created_at"), "terms_sent_at": None, "last_dm_at": None,
        "ai_temp": None, "ai_note": None, "currency": None,
        "manual_note": None, "manual_note_at": None, "ai_declined": None,
        "telegram": r.get("telegram"),
        **{k: None for k in _FORM_KEYS},
        "order_status": None,
        **crm_money.money_fields(None),
        "pay_state": crm_money.lead_pay_state([], None),
        "ai_pay_later": None, "ai_pay_by": None,
        "ai_invoice_sent": None, "ai_invoice_sent_at": None,
        "awaiting_source": crm_money.awaiting_source([], None),
        **{k: None for k in _LEAD_STATUS_KEYS},
        "lead_status_source": None,
        **_funnel_inputs(None, []),
        # the DM watcher's «wrote to the founder» on the registration.
        "dm_contacted_at": r.get("dm_contacted_at"),
        "pay_via": None, "member_of": None, "member_of_order": None,
        "origin": ORIGIN_WEBINAR,
        "webinar_event": r.get("event"),
        "webinar_registration_id": str(r["id"]),
        "app_source": None,
        "lead_channel": "webinar",
        "webinar_events": webinar_fields(
            registrant_registrations(r, group or [r]))["webinar_events"],
    }


_DIALOG_KEYS = ("dm_contacted_at", "last_sender", "last_founder_msg_at",
                "last_lead_msg_at", "lead_status_reopened_at")


def _funnel_inputs(app: dict[str, Any] | None,
                   orders: list[dict[str, Any]]) -> dict[str, Any]:
    """Row keys the funnel stage reads (crm_funnel.row_stage)."""
    a = app or {}
    waiting = [str(o.get("created_at") or "") for o in orders
               if str(o.get("status") or "") in crm_money.AWAITING_STATUSES]
    return {**{k: a.get(k) for k in _DIALOG_KEYS},
            "order_statuses": sorted({str(o.get("status") or "") for o in orders}),
            "awaiting_order_at": max(waiting) if waiting else None}


def _membership(member_of: dict[str, Any] | None, orders: list[dict[str, Any]],
                app: dict[str, Any]) -> dict[str, Any]:
    """row keys: pay_via / member_of / member_of_order (+ the inherited state)."""
    if member_of is None:
        return {"pay_via": None, "member_of": None, "member_of_order": None}
    out: dict[str, Any] = {"pay_via": None, "member_of": member_of,
                           "member_of_order": member_of["order_id"]}
    if crm_money.lead_pay_state(orders, app) not in _HELD_STATES:
        # The STATE only: the row's own order / money columns (an abandoned
        # checkout of the member's own) are blanked, so no surface (JSON, CSV,
        # the lead list) shows money for a member — the buyer's row carries it.
        out.update({k: None for k in _MEMBER_BLANK_KEYS})
        out.update(pay_state=member_of["pay_state"], pay_via=crm_members.PAY_VIA_MEMBER,
                   awaiting_source=[])
    return out


# order / money columns a member row (pay_via="member") never shows.
_MEMBER_BLANK_KEYS = ("order_id", "order_status", "tier", "chosen_method", "amount_minor",
                      "currency", *crm_money.money_fields(None))


# A lead that is already paid / on free access is not «в работе» either, and can
# never be closed as a refusal (422 LEAD_PAID).
_BOUGHT_STATES = (crm_money.PAY_PAID, crm_money.PAY_COMP)


def is_bought(lead: dict[str, Any]) -> bool:
    """Paid / comp, or covered by someone else's entitled order (member)."""
    return (lead.get("pay_state") in _BOUGHT_STATES
            or lead.get("pay_via") == crm_members.PAY_VIA_MEMBER)


LEAD_STATUS_SOURCES = ("founder", "ai")


def lead_status_source(row: dict[str, Any]) -> str | None:
    """Who closed the lead: founder | ai; None while it is open.

    A status without a source counts as the founder's.
    """
    if row.get("lead_status") is None:
        return None
    source = row.get("lead_status_source")
    return source if source in LEAD_STATUS_SOURCES else "founder"


def _tg_int(value: Any) -> int | None:
    """A tg id from a DB row (int or numeric string) as int, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def drop_team(apps: list[dict[str, Any]], orders: list[dict[str, Any]],
              team: frozenset[int]
              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove team / test accounts from the CRM rows — reporting only.

    An application goes when its ``tg_id`` is a team id; an order (with or
    without an application) goes when its ``bind_tg`` is a team id OR its linked
    application's ``tg_id`` is. A non-team application keeps its other orders.
    """
    if not team:
        return apps, orders
    team_app_ids = {str(a.get("id")) for a in apps if _tg_int(a.get("tg_id")) in team}
    kept_apps = [a for a in apps if str(a.get("id")) not in team_app_ids]
    kept_orders = [o for o in orders
                   if _tg_int(o.get("bind_tg")) not in team
                   and str(o.get("application_id") or "") not in team_app_ids]
    return kept_apps, kept_orders


async def webinar_rows() -> list[dict[str, Any]]:
    """Every webinar registration (read-only); [] when the read fails — the
    CRM then shows those orders as plain orders, it never fails on this."""
    try:
        return await db.webinar_registration_rows()
    except Exception as exc:  # optional enrichment of the CRM rows
        logger.warning("crm: webinar rows unavailable (%s)", type(exc).__name__)
        return []


async def _leads(with_registrants: bool = False) -> list[dict[str, Any]]:
    """The CRM leads without team accounts.

    ``with_registrants``: + webinar registrants without an
    application / order (team Telegram ids dropped too).
    """
    apps, orders = await db.crm_rows()
    apps, orders = drop_team(apps, orders, settings.crm_team_tg_ids)
    registrations = await webinar_rows()
    if with_registrants:
        team = set(settings.crm_team_tg_ids or ())
        registrations = [r for r in registrations if _tg_int(r.get("tg_id")) not in team]
    return build_leads(apps, orders, await db.crm_active_members(),
                       registrations, with_registrants=with_registrants)


