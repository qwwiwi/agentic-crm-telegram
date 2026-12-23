"""CRM API ``/crm/v1``: a payment link for a person. A STUB – read this first.

  * POST /persons/{id}/payment-links   crm:write

A real deployment asks a checkout here for a one-time link at the list price and
journals ``payment_link_issued``. No checkout or provider is included. What is here is
the contract
the MCP tool ``issue_payment_link`` speaks: the request is validated, then the answer
is 501 ``PAYMENT_PROVIDER_NOT_CONNECTED``. With ``CRM_PAYMENT_LINKS`` off (the default)
the route does not exist (404).

To connect your provider, replace the last line of ``issue_payment_link``:

  1. take the price from YOUR price list and refuse any other amount (an agent must
     never invent a price);
  2. ask the provider for a one-time link, passing the request's ``Idempotency-Key``;
  3. store the answer under that key before returning it, so a repeated call gives the
     same link and never a second invoice.

What already works without it is the read side: orders (``crm_orders``) and payments
(``crm_order_payments``) show up in the card and the timeline, and the SQL functions
``crm_record_order_payment`` / ``crm_reverse_order_payment`` keep a manual ledger.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import crm_write
from app.config import settings
from app.crm_http import _NO_STORE
from app.crm_keys import SCOPE_WRITE, CrmKey
from app.errors import AppError

_TG_MAX = 1 << 53


def _require_enabled() -> None:
    """The route exists only with the write side and CRM_PAYMENT_LINKS on."""
    if not (settings.crm_api and settings.crm_write and settings.crm_payment_links):
        raise AppError(404, "NOT_FOUND", "not found", headers=_NO_STORE)


router = APIRouter(prefix="/crm/v1", tags=["crm"], route_class=crm_write._WriteRoute,
                   dependencies=[Depends(_require_enabled)])


class PaymentLinkRequest(crm_write._Strict):
    """What a link needs: the product line, the money (minor units), who pays."""

    product: str = Field(pattern=r"^[a-z0-9_-]{1,40}$")
    tier: str | None = Field(default=None, pattern=r"^[a-z0-9_-]{1,40}$")
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    amount_minor: int = Field(gt=0, lt=_TG_MAX)
    email: str | None = Field(default=None, max_length=254)
    expires_in: Literal["24h", "3d", "7d"] = "24h"
    actor_tg: int | None = Field(default=None, gt=0, lt=_TG_MAX)


@router.post("/persons/{person_id}/payment-links")
async def issue_payment_link(person_id: str, request: Request,
                             key: CrmKey = Depends(crm_write._writer),
                             idempotency_key: str = Header("", alias="Idempotency-Key"),
                             x_request_id: str = Header("", alias="X-Request-Id")
                             ) -> JSONResponse:
    """Validate the request, then 501: no payment provider is connected."""
    crm_write._request_id(request, x_request_id)
    crm_write._uuid(person_id, "person_id")
    crm_write._idem_key(idempotency_key)
    req, _ = await crm_write._parse(request, PaymentLinkRequest)
    crm_write._actor(key, req.actor_tg)
    raise AppError(501, "PAYMENT_PROVIDER_NOT_CONNECTED",
                   "no payment provider is connected: see app/crm_payment_links.py",
                   headers=_NO_STORE)


# For the OpenAPI document (``crm_api.crm_openapi``).
OPENAPI_OPS: dict[str, tuple[type[BaseModel] | None, str]] = {
    "issue_payment_link": (PaymentLinkRequest, SCOPE_WRITE),
}
