"""Centralized error handling.

A typed `AppError`, a single error-response shape `{"error": {code, message, details?}}`, and FastAPI handlers
that map known errors to clean responses and never leak internals on 500.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Typed application error with an HTTP status and a stable error code.

    Attributes:
        status_code: HTTP status to return.
        code: Stable machine-readable code (e.g. "NOT_FOUND").
        message: Human-readable message safe to expose.
        details: Optional structured context.
        headers: Optional response headers. A dependency cannot set headers on
            the temporary `Response` and have them survive an exception, so a
            raiser that MUST control them (e.g. `Cache-Control: no-store` when the
            response is sensitive) passes them here.
    """

    def __init__(self, status_code: int, code: str, message: str,
                 details: Any | None = None, *,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def error_response(code: str, message: str, details: Any | None = None) -> dict[str, Any]:
    """Build the canonical error body."""
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return {"error": body}


# FastAPI's default error items carry ``input`` (the offending value; for a missing
# field, the WHOLE body) and ``ctx``. Every body of this API holds contacts, so nothing
# about the input is echoed: only ``type``, the location kind (body / query / path) and
# the names of known fields survive. Central rather than per-route: every current and
# future route under the prefix is covered.
_REDACT_ALL_PREFIXES: tuple[str, ...] = ("/crm/",)
_LOC_KINDS: frozenset[str] = frozenset({"body", "query", "path", "header", "cookie"})


def _type_and_place(item: Any) -> dict[str, Any]:
    """Only ``type`` and the location kind of one item (+ the field name unless the
    error is about an unknown key, whose name is the client's input)."""
    if not isinstance(item, dict):
        return {"type": "invalid"}
    loc = list(item.get("loc") or ())
    kind = [p for p in loc[:1] if p in _LOC_KINDS]
    field = [p for p in loc[1:2] if isinstance(p, str) and p.isidentifier()]
    if item.get("type") == "extra_forbidden" or not kind:
        field = []
    return {"type": str(item.get("type") or "invalid"), "loc": kind + field}


def register_error_handlers(app: FastAPI) -> None:
    """Attach error handlers to the FastAPI app."""

    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        # getattr: tolerate a subclass without `headers`.
        return JSONResponse(status_code=exc.status_code,
                            content=error_response(exc.code, exc.message, exc.details),
                            headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        # jsonable_encoder coerces non-serializable error context (e.g. the original
        # ValueError a custom field_validator raises, which pydantic v2 stashes in
        # ctx) into JSON-safe data — a bare exc.errors() can contain an Exception
        # object that json.dumps would choke on.
        errors = exc.errors()
        headers: dict[str, str] | None = None
        if request.url.path.startswith(_REDACT_ALL_PREFIXES):
            errors = [_type_and_place(e) for e in errors]
            headers = {"Cache-Control": "no-store"}
        return JSONResponse(status_code=400,
                            content=error_response("VALIDATION_ERROR",
                                                   "Invalid request payload",
                                                   jsonable_encoder(errors)),
                            headers=headers)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Log full detail server-side; never leak internals to the client.
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(status_code=500,
                            content=error_response("INTERNAL_ERROR", "Unexpected server error"))
