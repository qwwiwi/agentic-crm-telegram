"""``CRM_API`` and ``CRM_WRITE`` stop every matching route, and the access log keeps no
query and no person id."""

from __future__ import annotations

import logging
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from app import crm_api, main
from app.config import settings

# The one POST of the API that only reads.
_READ_POSTS = {"/crm/v1/persons:lookup"}


def _operations() -> list[tuple[str, str]]:
    """Every (METHOD, path) under /crm/ that the application serves."""
    return [(method.upper(), re.sub(r"\{[^}]+\}", "1", path))
            for path, item in main.app.openapi()["paths"].items() if path.startswith("/crm/")
            for method in item]


def _status(method: str, path: str) -> int:
    client = TestClient(main.app, raise_server_exceptions=False)
    return client.request(method, path, content=b"{", follow_redirects=False).status_code


def test_the_list_of_routes_covers_the_intake_and_the_merges() -> None:
    assert {("POST", "/crm/ingest/applications"), ("POST", "/crm/ingest/applications/bind-tg"),
            ("POST", "/crm/ingest/touches"), ("POST", "/crm/ingest/dm-events"),
            ("POST", "/crm/ingest/dm-messages"), ("POST", "/crm/ingest/notes"),
            ("POST", "/crm/people-layer/people/merge"),
            ("POST", "/crm/people-layer/people/unmerge")} <= set(_operations())


def test_api_off_every_crm_route_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", False)
    for method, path in _operations():
        assert _status(method, path) == 404, (method, path)


def test_write_off_every_writing_route_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_write", False)
    for method, path in _operations():
        if method != "GET" and path not in _READ_POSTS:
            assert _status(method, path) == 404, (method, path)


def test_write_off_keeps_the_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_write", False)
    # 401 = the route is there and asks for a key.
    for path in ("/crm/ingest/lead-messages?application_id=1", "/crm/people-layer/review",
                 "/crm/v1/persons"):
        assert _status("GET", path) == 401, path


@pytest.mark.parametrize("target, secret", [
    ("/crm/people-layer/people/resolve?email=anna%40example.com", "anna"),
    ("/crm/people-layer/people/6f1c2a3b-0000-4000-8000-000000000001", "6f1c2a3b"),
    ("/crm/people-layer/people/anna@example.com", "anna"),
    ("/crm/ingest/lead-messages?application_id=6f1c2a3b", "6f1c2a3b"),
    ("/api/v1/crm/persons?q=Anna", "Anna"),
    (f"/api/v1/crm/persons/{uuid.UUID(int=7)}/notes", str(uuid.UUID(int=7))),
    (f"/crm/v1/persons/{uuid.UUID(int=7)}", str(uuid.UUID(int=7))),
])
def test_the_access_log_keeps_no_query_and_no_person(target: str, secret: str) -> None:
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                               '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", target, "1.1", 200), None)
    for found in logging.getLogger("uvicorn.access").filters:
        found.filter(record)
    line = record.getMessage()
    assert secret not in line and "?" not in line, line
    assert target.split("/")[1] in line  # the route kind stays


@pytest.mark.parametrize("target", [
    "/crm/people-layer/x%0AFORGED-LINE",
    "/api/v1/x%0D%0AFORGED-LINE",
    "/crm/ingest/lead-messages/x%1B%5B2J",
])
def test_the_access_log_entry_stays_one_line(target: str) -> None:
    shown = crm_api.log_target(target)
    assert shown.isprintable(), repr(shown)
    assert "%" in shown  # still percent-encoded, not dropped
