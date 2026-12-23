"""The CRM screen's bridge (``app.ui``): the password, the session, the allowlist, the hidden key."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_keys, ratelimit, ui
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import PgCluster, PgRestStub

_KEY = "crmkey_test_screen_secret"
_PASSWORD = "correct horse"
_PERSON = "6f1c2a3b-0000-4000-8000-000000000001"


@pytest.fixture
def client(pg: PgCluster, tmp_path: Path,
           monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The screen over the real ``/crm/v1`` router with a founder key."""
    (tmp_path / "index.html").write_text("<h1>screen</h1>")
    digest = hashlib.sha256(_KEY.encode()).hexdigest()
    for name, value in {"crm_api": True, "ui_dir": str(tmp_path),
                        "ui_password": _PASSWORD, "ui_key": _KEY,
                        "crm_keys": f"screen:{digest}:crm:read|crm:founder"}.items():
        monkeypatch.setattr(settings, name, value)
    ratelimit.reset_for_tests()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(crm_api.router)
    assert ui.install(app, settings) is True
    crm_keys._LOOKUP_CACHE.clear()
    with PgRestStub(pg) as stub, TestClient(app) as http:
        monkeypatch.setattr(settings, "postgrest_url", stub.url)
        yield http
    ratelimit.reset_for_tests()


def _login(client: TestClient, password: str = _PASSWORD) -> int:
    return client.post("/api/v1/session", json={"password": password}).status_code


@pytest.mark.parametrize("missing", ["ui_dir", "ui_password", "ui_key"])
def test_the_screen_is_off_until_all_three_settings_are_there(
        missing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {"ui_dir": str(tmp_path), "ui_password": "p", "ui_key": "k"}.items():
        monkeypatch.setattr(settings, name, "" if name == missing else value)
    app = FastAPI()
    assert ui.install(app, settings) is False
    assert TestClient(app).get("/ui/").status_code == 404


def test_files_are_public_and_carry_a_strict_policy(client: TestClient) -> None:
    page = client.get("/")
    assert page.url.path == "/ui/" and "screen" in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert client.get("/ui/../app/config.py").status_code == 404


def test_no_session_no_data(client: TestClient) -> None:
    assert client.get("/api/v1/session").json() == {"signed_in": False}
    assert client.get("/api/v1/crm/model").status_code == 401
    assert _login(client, "wrong") == 401
    assert client.get("/api/v1/crm/model").status_code == 401


def test_login_reads_and_logout(client: TestClient) -> None:
    answer = client.post("/api/v1/session", json={"password": _PASSWORD})
    cookie = answer.headers["set-cookie"]
    assert answer.status_code == 204
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and _KEY not in cookie
    assert client.get("/api/v1/session").json() == {"signed_in": True}
    got = client.get("/api/v1/crm/model")
    assert got.status_code == 200 and "contact" in got.json()["data"]
    assert got.headers["cache-control"] == "no-store" and _KEY not in got.text
    client.delete("/api/v1/session")
    assert client.get("/api/v1/crm/model").status_code == 401


@pytest.mark.parametrize("cookie", ["", "1.abc", "9999999999.abc", "x.y", "99999999999999.a"])
def test_a_forged_or_expired_cookie_is_refused(client: TestClient, cookie: str) -> None:
    client.cookies.set(ui.COOKIE, cookie, path="/api/v1")
    assert client.get("/api/v1/crm/model").status_code == 401


def test_a_new_password_ends_old_sessions(client: TestClient,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    assert _login(client) == 204
    monkeypatch.setattr(settings, "ui_password", "another")
    assert client.get("/api/v1/crm/model").status_code == 401


def test_only_listed_reads_pass(client: TestClient) -> None:
    assert _login(client) == 204
    for path in ("openapi.json", "agents/a/keys", "people-layer/health", "persons/1/../../agents",
                 f"persons/{_PERSON}/status", "persons:lookup"):
        assert client.get(f"/api/v1/crm/{path}").status_code == 404, path
    for query in ("x=1", "limit=1&limit=2", "limit=", "q=" + "a" * 501, "q=%00"):
        assert client.get(f"/api/v1/crm/persons?{query}").status_code == 422, query
    for method in ("POST", "PATCH", "PUT", "DELETE"):
        assert client.request(method, f"/api/v1/crm/persons/{_PERSON}/notes",
                              json={}).status_code == 405, method


def test_a_wrong_screen_key_is_a_502_without_the_reason(
        client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_keys", "")
    assert _login(client) == 204
    got = client.get("/api/v1/crm/persons")
    assert got.status_code == 502 and got.json() == {"detail": ui.UNAVAILABLE}


def test_password_guessing_is_limited(client: TestClient) -> None:
    assert [_login(client, "guess") for _ in range(ui.LOGIN_LIMIT)] == [401] * ui.LOGIN_LIMIT
    assert _login(client) == 429


def test_a_forged_forwarded_address_does_not_reset_the_login_limit(client: TestClient) -> None:
    """No trusted proxy: the address is the connection's, the header is the client's word."""
    answers = [client.post("/api/v1/session", json={"password": "guess"},
                           headers={"X-Forwarded-For": f"10.0.0.{n}"}).status_code
               for n in range(ui.LOGIN_LIMIT + 2)]
    assert answers == [401] * ui.LOGIN_LIMIT + [429] * 2


def test_guesses_from_many_addresses_meet_one_shared_limit(client: TestClient) -> None:
    def guess(n: int, password: str = "guess") -> int:
        address = (f"10.1.{n // 250}.{n % 250 + 1}", 50000)
        other = TestClient(client.app, client=address)
        return other.post("/api/v1/session", json={"password": password}).status_code

    assert [guess(n) for n in range(ui.LOGIN_LIMIT_ALL)] == [401] * ui.LOGIN_LIMIT_ALL
    assert guess(ui.LOGIN_LIMIT_ALL, _PASSWORD) == 429
