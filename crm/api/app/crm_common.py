"""Order streams and the entitlement rule, shared by the money and lead modules (pure)."""

from __future__ import annotations

from typing import Any

#: Only ``stream='main'`` counts as a main sale; other streams share the table.
STREAM_LEGACY = "legacy"
STREAM_MAIN = "main"
#: An add-on offer inside the main stream: money, but not the main sale.
ADDON_WAVE = "addon"
TRIAL_TIER = "trial"
#: Order statuses that entitle the buyer (and the order's members) to the product.
ENTITLED_STATUSES = ("paid", "partially_paid", "comp", "fulfilled")


def is_main(order: dict[str, Any]) -> bool:
    """True only for an explicit ``stream='main'`` order."""
    return str(order.get("stream") or "") == STREAM_MAIN


def is_trial(order: dict[str, Any]) -> bool:
    """A trial order: never an entitlement."""
    return order.get("tier") == TRIAL_TIER


def is_entitled(order: dict[str, Any] | None) -> bool:
    """True when the order's status entitles its buyer to the product."""
    return (order is not None and not is_trial(order)
            and str(order.get("status") or "") in ENTITLED_STATUSES)
