"""CRM — pure money views of a main-stream order (no I/O).

Shared by the lead views, so «оплачено / осталось / следующий платёж» is
computed ONE way everywhere.

A founder-created «по счёту» order (provider ``invoice_manual``)
carries:
  * ``amount_paid_minor`` — the running total, written only by the
    ``crm_record_order_payment`` function together with its ledger row;
  * ``installments`` — the PLAN: ``[{n, amount_minor, due_label, due_date}]``.
Which part is covered is DERIVED by pouring the paid total into the parts in
order (waterfall) — the plan never stores money state.
"""

from __future__ import annotations

from typing import Any, Literal

from app import crm_common

MANUAL_PROVIDER = "invoice_manual"
PARTIALLY_PAID = "partially_paid"
# Statuses that settle the full price (no remaining debt).
_FULL_STATUSES = ("paid", "fulfilled")

# ── Payment state: ONE definition for every view ─────────────────
PayState = Literal["paid", "partial", "awaiting", "comp", "refunded", "none"]
PAY_PAID = "paid"          # money for the full price received
PAY_PARTIAL = "partial"    # an invoice paid in parts, not fully covered yet
PAY_AWAITING = "awaiting"  # order without money (pay_state); on a LEAD also the
                           # AI's DM promise / invoice (lead_pay_state)
PAY_COMP = "comp"          # free access (gift) — never counted as revenue
PAY_REFUNDED = "refunded"  # LEAD only: a refunded order, nothing paid / partial / comp
PAY_NONE = "none"          # no order / failed / cancelled (an ORDER: also refunded)
PAY_STATES: tuple[str, ...] = (PAY_PAID, PAY_PARTIAL, PAY_AWAITING, PAY_COMP,
                               PAY_REFUNDED, PAY_NONE)
AWAITING_STATUSES = ("created", "payment_pending")
COMP_STATUS = "comp"


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def is_manual_invoice(order: dict[str, Any]) -> bool:
    """A founder-created main-stream invoice order (the only kind paid in parts)."""
    return (crm_common.is_main(order)
            and str(order.get("provider") or "") == MANUAL_PROVIDER)


def tracks_paid_total(order: dict[str, Any]) -> bool:
    """The order's ``amount_paid_minor`` is the money received: a manual invoice, or
    any main-stream order a founder marked ``partially_paid``."""
    return is_manual_invoice(order) or (
        crm_common.is_main(order)
        and str(order.get("status") or "") == PARTIALLY_PAID)


def plan_parts(order: dict[str, Any]) -> list[dict[str, Any]]:
    """The planned parts, normalised; a missing/garbled plan = one part (the total)."""
    total = _int(order.get("amount_minor"))
    raw = order.get("installments")
    parts: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for i, item in enumerate(raw, start=1):
            if not isinstance(item, dict) or _int(item.get("amount_minor")) <= 0:
                return [{"n": 1, "amount_minor": total, "due_label": None,
                         "due_date": None}]
            parts.append({"n": _int(item.get("n")) or i,
                          "amount_minor": _int(item.get("amount_minor")),
                          "due_label": item.get("due_label") or None,
                          "due_date": item.get("due_date") or None})
    if not parts:
        parts = [{"n": 1, "amount_minor": total, "due_label": None, "due_date": None}]
    return parts


def paid_minor(order: dict[str, Any]) -> int:
    """Money received for the order (kopecks).

    Manual invoice orders: the ledger total; a partially paid main-stream order: its
    ``amount_paid_minor``. Any other order: the full price once settled
    (paid / fulfilled), else 0 (a comp/gift is free — 0).
    """
    if tracks_paid_total(order):
        return _int(order.get("amount_paid_minor"))
    if str(order.get("status") or "") in _FULL_STATUSES:
        return _int(order.get("amount_minor"))
    return 0


def pay_state(order: dict[str, Any] | None) -> PayState:
    """paid | partial | awaiting | comp | none of one ORDER (None → none).

    Lead rows use ``lead_pay_state`` (this + the AI's DM flags).
    """
    status = str((order or {}).get("status") or "")
    if status in _FULL_STATUSES:
        return "paid"
    if status == PARTIALLY_PAID:
        return "partial"
    if status in AWAITING_STATUSES:
        return "awaiting"
    if status == COMP_STATUS:
        return "comp"
    return "none"


# Why a lead is «Ждут оплату» (``awaiting_source``), in this order.
AWAITING_ORDER = "order"        # an order without money (fact)
AWAITING_PROMISED = "promised"  # AI: promised in the DM to pay later (ai_pay_later)
AWAITING_INVOICE = "invoice"    # AI: invoice / requisites exchanged in the DM


REFUNDED_STATUS = "refunded"  # order status; on a lead → PAY_REFUNDED


def _newest(orders: list[dict[str, Any]], statuses: tuple[str, ...]
            ) -> dict[str, Any] | None:
    hits = [o for o in orders if str(o.get("status") or "") in statuses]
    return max(hits, key=lambda o: str(o.get("updated_at") or o.get("created_at")
                                       or "")) if hits else None


def pay_order(orders: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """The order that carries the lead's money (paid → comp → partial), newest first.

    None when no order of the lead holds money. The money columns of a lead row
    (paid / remaining / next part) come from this order, so they always agree with
    its ``pay_state``.
    """
    for statuses in (_FULL_STATUSES, (COMP_STATUS,), (PARTIALLY_PAID,)):
        hit = _newest(list(orders or []), statuses)
        if hit is not None:
            return hit
    return None


def awaiting_source(orders: list[dict[str, Any]] | None,
                    app: dict[str, Any] | None) -> list[str]:
    """Subset of ["order", "promised", "invoice"]; [] unless the lead is awaiting.

    Over ALL the lead's orders, by PAYMENT priority (``lead_pay_state``). A
    refunded order (with nothing paid / partial / comp) makes the lead
    ``refunded``: the AI's DM flags are ignored. A cancelled / expired order does NOT block them (an
    abandoned checkout — the intent may still be live).
    """
    orders = list(orders or [])
    statuses = {str(o.get("status") or "") for o in orders}
    if pay_order(orders) is not None or REFUNDED_STATUS in statuses:
        return []
    a = app or {}
    out: list[str] = []
    if statuses & set(AWAITING_STATUSES):
        out.append(AWAITING_ORDER)
    if a.get("ai_pay_later") is True:
        out.append(AWAITING_PROMISED)
    if a.get("ai_invoice_sent") is True:
        out.append(AWAITING_INVOICE)
    return out


def lead_pay_state(orders: list[dict[str, Any]] | None,
                   app: dict[str, Any] | None) -> PayState:
    """ONE lead-level payment state over ALL the lead's orders + the AI's DM flags.

    Priority:
      1. any paid / fulfilled order → paid
      2. else any comp order → comp
      3. else any partially_paid order → partial
      4. else any refunded order → refunded (never awaiting, DM flags ignored)
      5. else any created / payment_pending order OR ai_pay_later OR
         ai_invoice_sent → awaiting (cancelled / expired never block this)
      6. else none
    Independent of the STAGE (``crm_leads._best_order``), which is unchanged.
    """
    held = pay_order(orders)
    if held is not None:
        return pay_state(held)
    if any(str(o.get("status") or "") == REFUNDED_STATUS for o in orders or []):
        return PAY_REFUNDED
    return PAY_AWAITING if awaiting_source(orders, app) else PAY_NONE


def received_minor(order: dict[str, Any] | None) -> int:
    """Money actually received for the order (kopecks); 0 without an order."""
    return paid_minor(order) if order else 0


def allocate(order: dict[str, Any],
             payments: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Parts with ``paid_minor`` (+ ``paid_at`` when ``payments`` are given).

    The paid total is poured into the parts in order. With the ledger rows
    (oldest first) a fully covered part also gets the date of the transfer that
    completed it.
    """
    parts = plan_parts(order)
    left = paid_minor(order)
    # Cumulative ledger of the payments that STAND (a voided payment and its
    # reversal row cancel out): (running total after the payment, its paid_at).
    voided = {str(p.get("reverses_payment_id")) for p in payments or []
              if p.get("reverses_payment_id")}
    marks: list[tuple[int, Any]] = []
    running = 0
    for p in payments or []:
        if (str(p.get("kind") or "payment") != "payment"
                or str(p.get("id") or "") in voided):
            continue
        running += _int(p.get("amount_minor"))
        marks.append((running, p.get("paid_at")))
    boundary = 0
    out = []
    for part in parts:
        amount = part["amount_minor"]
        covered = min(amount, max(left, 0))
        left -= covered
        boundary += amount
        paid_at = None
        if covered == amount and marks:
            paid_at = next((at for total, at in marks if total >= boundary), None)
        out.append({**part, "paid_minor": covered, "paid_at": paid_at})
    return out


def next_part(order: dict[str, Any]) -> dict[str, Any] | None:
    """The first part not fully covered: ``{n, amount_minor (still due), due_*}``."""
    if not tracks_paid_total(order) or str(order.get("status") or "") in _FULL_STATUSES:
        return None
    for part in allocate(order):
        due = part["amount_minor"] - part["paid_minor"]
        if due > 0:
            return {"n": part["n"], "amount_minor": due,
                    "due_label": part["due_label"], "due_date": part["due_date"]}
    return None


def money_fields(order: dict[str, Any] | None) -> dict[str, Any]:
    """Flat CRM fields: payer type, paid, remaining, next part (or None)."""
    if not order:
        return {"payer_type": None, "amount_paid_minor": None, "remaining_minor": None,
                "next_part_minor": None, "next_part_due": None}
    paid = paid_minor(order)
    remaining: int | None = None
    if tracks_paid_total(order):
        remaining = max(_int(order.get("amount_minor")) - paid, 0)
    elif str(order.get("status") or "") in _FULL_STATUSES:
        remaining = 0
    nxt = next_part(order)
    return {
        "payer_type": order.get("payer_type") or "person",
        "amount_paid_minor": paid,
        "remaining_minor": remaining,
        "next_part_minor": nxt["amount_minor"] if nxt else None,
        "next_part_due": (nxt["due_date"] or nxt["due_label"]) if nxt else None,
    }
