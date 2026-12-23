"""Which source row a lead row stands for (its application, else its order, else its
webinar registration): the key that joins the lead list with the people layer."""

from __future__ import annotations

from typing import Any

APPLICATIONS = "crm_applications"
ORDERS = "crm_orders"
REGISTRATIONS = "crm_registrations"
# Lead row column → the source table its id belongs to, in priority order.
_ROW_KEYS = (("application_id", APPLICATIONS), ("order_id", ORDERS),
             ("webinar_registration_id", REGISTRATIONS))

RowKey = tuple[str, str]


def row_key(row: dict[str, Any]) -> RowKey | None:
    """The source row a lead row stands for: application, else order, else the
    webinar registration of a registrant-only row."""
    for column, table in _ROW_KEYS:
        if value := row.get(column):
            return table, str(value)
    return None
