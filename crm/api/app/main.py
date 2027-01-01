"""The CRM API application: ``uvicorn app.main:app``."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app import (crm_agents, crm_api, crm_contacts, crm_dm_archive, crm_forms, crm_intake,
                 crm_payment_links, crm_people_api, crm_people_linker, crm_write, http_pool,
                 pgrest, public_demo, public_gate, ui)
from app.config import settings
from app.errors import AppError, register_error_handlers

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL: ours carry e-mails and Telegram ids in the filters.
logging.getLogger("httpx").setLevel(logging.WARNING)


class _AccessLogFilter(logging.Filter):
    """The uvicorn access log never shows the query or the ids of a route that carries
    people's data (``crm_api.log_target``)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], crm_api.log_target(args[2]), *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(_AccessLogFilter())


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Run the people linker while the API is up; close the pools on shutdown."""
    linker = asyncio.create_task(crm_people_linker.linker_loop())
    try:
        yield
    finally:
        linker.cancel()
        with suppress(asyncio.CancelledError):
            await linker
        await crm_api.aclose()
        await http_pool.aclose_all()
        pgrest.close_shared()


if settings.public_demo:
    # At import, before there is anything to serve: no flag of the server can skip it.
    public_demo.prepare(settings)
    public_demo.require_demo_data(settings.database_url)

# No public docs: the /crm/v1 document is served to a key at /crm/v1/openapi.json.
app = FastAPI(title="CRM API", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)
register_error_handlers(app)
app.add_middleware(crm_api.FlagGate)


@app.get("/health")
async def health() -> dict[str, str | bool]:
    """Liveness only: no database, no key. The public demo says ok only with the public mode on
    and a database just found to be the demo seed (``public_gate.ready``)."""
    if not settings.public_demo:
        return {"status": "ok"}
    if not await public_gate.ready():
        raise AppError(503, "NOT_READY", "the demo database is not available")
    return {"status": "ok", "public_demo": True}


app.include_router(crm_forms.router)
app.include_router(crm_intake.router)
app.include_router(crm_dm_archive.router)
app.include_router(crm_people_api.router)
app.include_router(crm_agents.read_router)
app.include_router(crm_agents.write_router)
app.include_router(crm_payment_links.router)
app.include_router(crm_write.router)
app.include_router(crm_contacts.router)
# LAST of /crm/v1: its catch-all 404 would shadow the routes above.
app.include_router(crm_api.router)
ui.install(app, settings)
if settings.public_demo:
    app.add_middleware(public_gate.Gate)
    public_demo.install(app, settings)  # outside the gate: a refusal has the security headers too
