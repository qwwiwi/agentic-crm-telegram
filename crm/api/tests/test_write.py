"""The journal, statuses and other writes of /crm/v1. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.

Every cell of the status matrix (agent, founder, AI, the auto-reopen), idempotency replay
and 422, If-Match, the backfill run twice, scopes, the key table with the env fallback, the
flag gates, no-store / no input echo / audit rows without contacts, the append-only journal.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_intake, crm_keys, crm_write, db, main, ratelimit
from app.config import settings
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_write.router)
app.include_router(crm_api.router)
app.include_router(crm_intake.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_AGENT = "crmkey_test_alpha_secret"
_READER = "crmkey_test_reader_secret"
_OWNER = "crmkey_test_owner_secret"
_TABLE = "crmkey_test_table_secret"


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _h(key: str = _AGENT, idem: str | None = "new", **extra: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}", **extra}
    if idem is not None:
        headers["Idempotency-Key"] = str(uuid.uuid4()) if idem == "new" else idem
    return headers


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_keys",
                        f"alpha:{_sha(_AGENT)}:crm:read|crm:write,"
                        f"reader:{_sha(_READER)}:crm:read,"
                        f"owner-screen:{_sha(_OWNER)}:crm:read|crm:write|crm:founder")
    monkeypatch.setattr(settings, "crm_keys", f"{settings.crm_keys},{fx.BOT_ENTRY}")
    monkeypatch.setattr(settings, "founder_tg_id", fx.FOUNDER)
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", "", raising=False)
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    ratelimit._rl_hits.clear()
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    crm_keys._LOOKUP_CACHE.clear()


@pytest.fixture
def people(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    ids = fx.seed(pg)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield ids


def _q(pg: PgCluster, sql: str) -> Any:
    out = pg.value(sql)
    return json.loads(out) if out[:1] in ("{", "[") else out


def _events(pg: PgCluster, person: str, kind: str | None = None) -> list[dict[str, Any]]:
    cond = f" and kind = '{kind}'" if kind else ""
    return _q(pg, "select coalesce(json_agg(e order by e.id), '[]') from crm_events e "
                  f"where person_id = '{person}'{cond}")


def _state(pg: PgCluster, person: str) -> dict[str, Any] | None:
    out = pg.value(f"select row_to_json(s) from crm_state s where person_id = '{person}'")
    return json.loads(out) if out else None


def _ago(**delta: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


# ── flags, auth, scopes, keys ────────────────────────────────────────────────

def test_write_flag_off_every_write_route_is_404(people: dict[str, str], pg: PgCluster,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_write", False)
    pid = people["anna"]
    for method, path in (("POST", f"/persons/{pid}/status"), ("GET", f"/persons/{pid}/notes"),
                         ("POST", f"/persons/{pid}/notes"), ("POST", f"/persons/{pid}/tags"),
                         ("POST", f"/persons/{pid}/next-actions"), ("PATCH", "/next-actions/1"),
                         ("POST", f"/persons/{pid}/promises"), ("PATCH", "/promises/1"),
                         ("POST", f"/persons/{pid}/primary-contact")):
        r = client.request(method, _BASE + path, content=b"{", headers=_h())
        assert r.status_code == 404, (method, path, r.text)
        assert r.headers["cache-control"] == "no-store"
    # The F0 reads stay as they were.
    assert client.get(f"{_BASE}/persons/{pid}", headers=_h()).status_code == 200
    assert pg.value("select count(*) from crm_audit") == "0"


def test_api_flag_off_is_404_before_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", False)
    real = TestClient(main.app)
    pid = uuid.uuid4()
    for method, path in (("POST", f"/persons/{pid}/status"), ("PATCH", "/promises/1"),
                         ("POST", f"/persons/{pid}/primary-contact")):
        r = real.request(method, _BASE + path, content=b"{", headers=_h())
        assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"


def test_write_routes_reachable_in_the_real_app(people: dict[str, str]) -> None:
    """main.app registers the write router before the F0 catch-all."""
    real = TestClient(main.app)
    r = real.post(f"{_BASE}/persons/{people['anna']}/notes", json={"body": "из main"},
                  headers=_h())
    assert r.status_code == 201, r.text


def test_scopes(people: dict[str, str]) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/notes"
    r = client.post(url, json={"body": "x"}, headers=_h(_READER))
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN_SCOPE"
    assert client.get(url, headers=_h(_READER)).status_code == 200
    r = client.post(url, json={"body": "x"}, headers=_h("wrong"))
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert client.post(url, json={"body": "x"}, headers={"Idempotency-Key": str(uuid.uuid4())}
                       ).status_code == 401
    # A founder decision needs crm:founder AND the founder's tg.
    body = {"status": "declined", "reason": "price", "note": "дорого", "actor_tg": fx.FOUNDER}
    r = client.post(f"{_BASE}/persons/{pid}/status", json=body, headers=_h())
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN_SCOPE"
    r = client.post(f"{_BASE}/persons/{pid}/status", json={**body, "actor_tg": 42},
                    headers=_h(_OWNER))
    assert r.status_code == 403 and r.json()["error"]["code"] == "OWNER_ONLY"
    r = client.post(f"{_BASE}/persons/{pid}/status", json=body, headers=_h(_OWNER))
    assert r.status_code == 200, r.text
    assert r.json()["status"]["source"] == "founder"


def test_key_table_replaces_env_keys_per_name(people: dict[str, str], pg: PgCluster,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}"
    # Empty table: an env key (alpha, crm:read) keeps working.
    assert client.get(url, headers=_h()).status_code == 200
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('alpha-t', '{_sha(_TABLE)}', array['crm:read', 'crm:write']), "
           f"('old', '{_sha('crmkey_old')}', array['crm:read']), "
           f"('late', '{_sha('crmkey_late')}', array['crm:read'])")
    pg.sql("update crm_api_keys set revoked_at = now() where name = 'old'; "
           "update crm_api_keys set expires_at = now() - interval '1 minute' "
           "where name = 'late'")
    crm_keys._LOOKUP_CACHE.clear()
    assert client.get(url, headers=_h(_TABLE)).status_code == 200
    r = client.post(f"{url}/notes", json={"body": "ключ из таблицы"}, headers=_h(_TABLE))
    assert r.status_code == 201, r.text
    r = client.get(url, headers=_h("crmkey_old"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "KEY_REVOKED"
    r = client.get(url, headers=_h("crmkey_late"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "KEY_EXPIRED"
    # Other names in the table (even revoked / expired ones) never lock out the
    # env key of alpha: no row is named «alpha».
    assert client.get(url, headers=_h()).status_code == 200
    # A revoked row of the SAME name: the env key of that name is ignored.
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes, revoked_at) values "
           f"('alpha', '{_sha('crmkey_new_alpha')}', array['crm:read'], now())")
    crm_keys._LOOKUP_CACHE.clear()
    r = client.get(url, headers=_h())
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"
    # The founder's env key (another name) still works.
    assert client.get(url, headers=_h(_OWNER)).status_code == 200
    # Flag off: the table is still read – a table key keeps working, the
    # env key shadowed by a revoked row of its name stays out.
    monkeypatch.setattr(settings, "crm_write", False)
    crm_keys._LOOKUP_CACHE.clear()
    assert client.get(url, headers=_h(_TABLE)).status_code == 200
    r = client.get(url, headers=_h())
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"
    r = client.get(url, headers=_h("crmkey_old"))
    assert r.status_code == 401 and r.json()["error"]["code"] == "KEY_REVOKED"


def test_key_lookup_is_cached_briefly(people: dict[str, str], pg: PgCluster,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"{_BASE}/persons/{people['anna']}"
    calls: list[str] = []
    real = db.crm_people_rpc

    async def counting(name: str, body: dict[str, Any], **kw: Any) -> Any:
        calls.append(name)
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", counting)
    for _ in range(3):
        assert client.get(url, headers=_h()).status_code == 200
    assert calls.count("crm_key_lookup") == 1


def test_key_table_rejects_unknown_scopes(pg: PgCluster, people: dict[str, str]) -> None:
    r = pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
               f"('x', '{_sha('k')}', array['crm:pii'])", check=False)
    assert r.returncode != 0 and "crm_api_keys_scopes_check" in r.stderr


def test_rate_limit_60_per_key_shared_by_reads_and_writes(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "true")
    ratelimit._rl_hits.clear()
    url = f"{_BASE}/persons/{people['anna']}/notes"
    for n in range(60):
        r = client.post(url, json={}, headers=_h()) if n % 2 else client.get(url, headers=_h())
        assert r.status_code in (200, 400), (n, r.text)
    r = client.post(url, json={"body": "x"}, headers=_h())
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"
    assert r.headers["cache-control"] == "no-store"


# ── idempotency, If-Match, hygiene, audit ────────────────────────────────────

def test_idempotency_replay_and_reuse(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/notes"
    key = str(uuid.uuid4())
    r1 = client.post(url, json={"body": "Перезвонить в среду"}, headers=_h(idem=key))
    r2 = client.post(url, json={"body": "Перезвонить в среду"}, headers=_h(idem=key))
    assert r1.status_code == r2.status_code == 201
    assert r1.content == r2.content
    assert r2.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in r1.headers
    assert len(_events(pg, pid, "note_added")) == 1
    r3 = client.post(url, json={"body": "Другое"}, headers=_h(idem=key))
    assert r3.status_code == 422 and r3.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    # Another person under the same key is another request too.
    r4 = client.post(f"{_BASE}/persons/{people['boris']}/notes",
                     json={"body": "Перезвонить в среду"}, headers=_h(idem=key))
    assert r4.status_code == 422
    # Another key (agent) may use the same Idempotency-Key value.
    r5 = client.post(url, json={"body": "Перезвонить в среду"}, headers=_h(_OWNER, idem=key))
    assert r5.status_code == 201 and r5.json()["note_id"] != r1.json()["note_id"]
    for missing in (None, "not-a-uuid"):
        r = client.post(url, json={"body": "x"}, headers=_h(idem=missing))
        assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_status_replay_and_refusals_not_stored(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/status"
    key = str(uuid.uuid4())
    body = {"status": "postponed", "reason": "not_now",
            "until": (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()}
    r1 = client.post(url, json=body, headers=_h(idem=key))
    assert r1.status_code == 200, r1.text
    r2 = client.post(url, json=body, headers=_h(idem=key))
    assert r2.content == r1.content and r2.headers["idempotent-replayed"] == "true"
    assert len(_events(pg, pid, "status_changed")) == 1
    # A refusal is not stored: the same key is checked again (and may pass later).
    gleb = f"{_BASE}/persons/{people['gleb']}/status"
    key2 = str(uuid.uuid4())
    decl = {"status": "declined", "reason": "price", "note": "дорого"}
    for _ in range(2):
        r = client.post(gleb, json=decl, headers=_h(idem=key2))
        assert r.status_code == 422 and r.json()["error"]["code"] == "PERSON_BOUGHT"
        assert "idempotent-replayed" not in r.headers
    assert _q(pg, f"select count(*) from crm_idempotency where idem_key = '{key2}'") == "0"


def test_if_match_version(people: dict[str, str]) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/status"
    body = {"status": "declined", "reason": "price", "note": "дорого"}
    r = client.post(url, json=body, headers=_h(**{"If-Match": '"5"'}))
    assert r.status_code == 412 and r.json()["error"]["code"] == "VERSION_MISMATCH"
    assert r.json()["error"]["details"] == {"version": 0}
    r = client.post(url, json=body, headers=_h(**{"If-Match": '"0"'}))
    assert r.status_code == 200 and r.json()["version"] == 1
    r = client.post(url, json={"status": "open"}, headers=_h(**{"If-Match": "0"}))
    assert r.status_code == 412 and r.json()["error"]["details"]["version"] == 1
    r = client.post(url, json=body, headers=_h(**{"If-Match": "abc"}))
    assert r.status_code == 400
    # The next action shares the version.
    due = _ago(hours=-5)
    r = client.post(f"{_BASE}/persons/{pid}/next-actions",
                    json={"kind": "reply", "text": "ответить", "due_at": due},
                    headers=_h(**{"If-Match": '"1"'}))
    assert r.status_code == 201 and r.json()["version"] == 2


def test_concurrent_writes_with_one_version_one_wins(people: dict[str, str],
                                                     pg: PgCluster) -> None:
    """The per-person lock serializes the RPCs; two writers holding the
    same version – exactly one passes, the other gets 412 VERSION_MISMATCH."""
    from concurrent.futures import ThreadPoolExecutor

    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/status"
    bodies = (_DECL, _POST)

    def call(body: dict[str, Any]) -> int:
        return client.post(url, json=body, headers=_h(**{"If-Match": '"0"'})).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(pool.map(call, bodies))
    assert codes == [200, 412], codes
    assert len(_events(pg, pid, "status_changed")) == 1
    st = _state(pg, pid)
    assert st is not None and st["version"] == 1


def test_no_input_echo_no_store_request_id(people: dict[str, str]) -> None:
    pid = people["anna"]
    secret = "victim@example.com"
    for path, body in ((f"/persons/{pid}/status", {"status": secret}),
                       (f"/persons/{pid}/notes", {"body": "", "extra": secret}),
                       (f"/persons/{pid}/primary-contact", {"kind": "email", "email": 7}),
                       (f"/persons/{pid}/tags", {"add": [{"kind": "pain", "tag": secret}]})):
        r = client.post(_BASE + path, json=body, headers=_h())
        assert r.status_code == 400, (path, r.text)
        assert secret not in r.text and "input" not in r.text, r.text
        assert r.headers["cache-control"] == "no-store"
    r = client.post(f"{_BASE}/persons/{pid}/notes", json={"body": "x"},
                    headers=_h(**{"X-Request-Id": "req_abc"}))
    assert r.status_code == 201 and r.headers["x-request-id"] == "req_abc"
    assert r.headers["cache-control"] == "no-store"
    r = client.get(f"{_BASE}/persons/{pid}/notes", headers=_h())
    assert r.headers["cache-control"] == "no-store"
    r = client.post(f"{_BASE}/persons/not-a-uuid/notes", json={"body": "x"}, headers=_h())
    assert r.status_code == 400 and "not-a-uuid" not in r.text


def test_access_label_hides_ids_of_write_routes() -> None:
    pid = str(uuid.uuid4())
    for target in (f"/crm/v1/persons/{pid}/status", f"/crm/v1/persons/{pid}/primary-contact",
                   f"/crm/v1/persons/{pid}/notes?before=5"):
        assert crm_api.access_label(target) == "/crm/v1/persons/<redacted>"
    for target in ("/crm/v1/next-actions/17", "/crm/v1/promises/9"):
        assert crm_api.access_label(target) == "/crm/v1/<redacted>"


def test_audit_row_per_write_without_contacts(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    client.post(f"{_BASE}/persons/{pid}/primary-contact",
                json={"kind": "email", "email": "anna@old.example"}, headers=_h())
    client.post(f"{_BASE}/persons/{pid}/status", json={"status": "declined"}, headers=_h())
    client.get(f"{_BASE}/persons/{pid}/notes", headers=_h())
    client.post(f"{_BASE}/persons/{pid}/notes", json={"body": "x"}, headers=_h("wrong"))
    rows = _q(pg, "select coalesce(json_agg(a order by id), '[]') from crm_audit a")
    assert [(r["key_name"], r["method"], r["route"], r["person_id"], r["status"],
             r["error_code"]) for r in rows] == [
        ("alpha", "POST", "/crm/v1/persons/{person_id}/primary-contact", pid, 200, None),
        ("alpha", "POST", "/crm/v1/persons/{person_id}/status", pid, 400, "VALIDATION_ERROR")]
    assert "anna@" not in json.dumps(rows)
    assert all(r["request_id"] for r in rows)


# ── the status matrix (every cell) ─────────────────────────────────────

# name → (state before | None, actor, request, facts, expected http, expected code)
# state: (status, source, status_at sql); facts: bought / inbound / outbound (sql).
_INBOUND_AFTER = {"last_inbound_at": "now() - interval '1 hour'"}
_QUIET = {"last_inbound_at": "now() - interval '6 days'",
          "last_outbound_at": "now() - interval '4 days'"}
_DECL = {"status": "declined", "reason": "price", "note": "дорого"}
_POST = {"status": "postponed", "reason": "not_now",
         "until": (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()}
_NORESP = {"status": "no_response", "reason": "other", "note": "молчит"}
_OPEN = {"status": "open"}
_CLOSED_2D = "now() - interval '2 days'"
MATRIX: dict[str, tuple[Any, str, dict[str, Any], dict[str, str], int, str | None]] = {
    # agent (crm:write) from open
    "agent_open_declined": (None, "agent", _DECL, {}, 200, None),
    "agent_open_postponed": (None, "agent", _POST, {}, 200, None),
    "agent_open_no_response_after_quiet": (None, "agent", _NORESP, _QUIET, 200, None),
    "agent_open_no_response_person_wrote_last": (
        None, "agent", _NORESP, {"last_inbound_at": "now() - interval '1 day'",
                                 "last_outbound_at": "now() - interval '5 days'"},
        409, "TRANSITION_NOT_ALLOWED"),
    "agent_open_no_response_too_soon": (
        None, "agent", _NORESP, {"last_inbound_at": "now() - interval '3 days'",
                                 "last_outbound_at": "now() - interval '2 days'"},
        409, "TRANSITION_NOT_ALLOWED"),
    "agent_open_no_response_never_wrote": (
        None, "agent", _NORESP, {"last_outbound_at": "now() - interval '5 days'"},
        409, "TRANSITION_NOT_ALLOWED"),
    "agent_open_open_noop": (None, "agent", _OPEN, {}, 200, "noop"),
    "agent_open_bought_declined": (None, "agent", _DECL, {"bought": "true"}, 422,
                                   "PERSON_BOUGHT"),
    # agent from a closed status set by an agent / the AI / unknown
    "agent_declined_agent_postponed": (("declined", "agent", _CLOSED_2D), "agent", _POST, {},
                                       200, None),
    "agent_declined_agent_declined_other_reason": (
        ("declined", "agent", _CLOSED_2D), "agent",
        {"status": "declined", "reason": "not_now", "note": "позже"}, {}, 200, None),
    "agent_declined_agent_same_noop": (("declined", "agent", _CLOSED_2D), "agent",
                                       _DECL, {}, 200, "noop"),
    "agent_declined_agent_no_response_any_time": (("declined", "agent", _CLOSED_2D), "agent",
                                                   _NORESP, {}, 200, None),
    "agent_declined_ai_no_response_after_quiet": (("declined", "ai", _CLOSED_2D), "agent",
                                                  _NORESP, _QUIET, 200, None),
    "agent_reopen_agent_after_inbound": (("declined", "agent", _CLOSED_2D), "agent", _OPEN,
                                         _INBOUND_AFTER, 200, None),
    "agent_reopen_ai_after_inbound": (("declined", "ai", _CLOSED_2D), "agent", _OPEN,
                                      _INBOUND_AFTER, 200, None),
    "agent_reopen_unknown_after_inbound": (("postponed", "unknown", _CLOSED_2D), "agent", _OPEN,
                                           _INBOUND_AFTER, 200, None),
    "agent_reopen_without_new_inbound": (
        ("declined", "agent", _CLOSED_2D), "agent", _OPEN,
        {"last_inbound_at": "now() - interval '3 days'"}, 409, "TRANSITION_NOT_ALLOWED"),
    "agent_reopen_bought_after_inbound": (("declined", "agent", _CLOSED_2D), "agent", _OPEN,
                                          {**_INBOUND_AFTER, "bought": "true"}, 200, None),
    "agent_founder_status_reopen": (("declined", "founder", _CLOSED_2D), "agent", _OPEN,
                                    _INBOUND_AFTER, 409, "FOUNDER_DECISION"),
    "agent_founder_status_other_status": (("declined", "founder", _CLOSED_2D), "agent", _POST,
                                          {}, 409, "FOUNDER_DECISION"),
    "agent_founder_status_bought_first": (("postponed", "founder", _CLOSED_2D), "agent", _DECL,
                                          {"bought": "true"}, 409, "FOUNDER_DECISION"),
    # founder (crm:founder + FOUNDER_TG_ID)
    "founder_open_no_response_without_rule": (
        None, "founder", {"status": "no_response"},
        {"last_inbound_at": "now() - interval '1 hour'"}, 200, None),
    "founder_open_declined_without_reason": (None, "founder", {"status": "declined"}, {},
                                             200, None),
    "founder_reopen_own_without_inbound": (("declined", "founder", _CLOSED_2D), "founder",
                                           _OPEN, {}, 200, None),
    "founder_overrides_agent": (("declined", "agent", _CLOSED_2D), "founder", _POST, {},
                                200, None),
    "founder_changes_own": (("postponed", "founder", _CLOSED_2D), "founder", _DECL, {},
                            200, None),
    "founder_confirms_agent_status": (("declined", "agent", _CLOSED_2D), "founder", _DECL, {},
                                      200, None),
    "founder_bought_declined": (None, "founder", _DECL, {"bought": "true"}, 422,
                                "PERSON_BOUGHT"),
}


def _set_state(pg: PgCluster, person: str, state: Any) -> None:
    pg.sql(f"delete from crm_state where person_id = '{person}'")
    if state is None:
        return
    status, source, at = state
    reason = "'price'" if status == "declined" else "'not_now'"
    until = "'2099-01-01'" if status == "postponed" else "null"
    note = "'дорого'" if status == "declined" else "null"
    pg.sql("insert into crm_state (person_id, status, status_reason, status_note, "
           "status_until, status_source, status_at, version) values "
           f"('{person}', '{status}', {reason}, {note}, {until}, '{source}', {at}, 3)")


def _call_status(pg: PgCluster, person: str, req: dict[str, Any], actor: str,
                 facts: dict[str, str]) -> dict[str, Any]:
    fact_sql = ", ".join(f"'{k}', {v}" for k, v in facts.items())
    ctx = ("jsonb_build_object('mode', 'api', 'actor', 'alpha', 'actor_kind', "
           f"'{actor}', 'founder_tg', {fx.FOUNDER}, 'facts', jsonb_build_object({fact_sql}))")
    req_sql = json.dumps({k: v for k, v in req.items() if v is not None}).replace("'", "''")
    return _q(pg, f"select crm_set_status('{person}', null, '{req_sql}'::jsonb, {ctx})")


@pytest.mark.parametrize("name", sorted(MATRIX))
def test_status_matrix(people: dict[str, str], pg: PgCluster, name: str) -> None:
    state, actor, req, facts, http, code = MATRIX[name]
    pid = people["vera"]  # no application: the state alone
    _set_state(pg, pid, state)
    before = len(_events(pg, pid))
    out = _call_status(pg, pid, req, actor, facts)
    if code is not None and code != "noop":
        assert out.get("error") == code and out.get("http") == http, out
        if code in ("TRANSITION_NOT_ALLOWED", "FOUNDER_DECISION"):
            assert "allowed" in out["details"], out
        assert len(_events(pg, pid)) == before
        return
    assert out.get("http") == http and "error" not in out, out
    body = out["body"]
    assert body["changed"] is (code != "noop"), out
    assert body["status"]["value"] == req["status"]
    events = _events(pg, pid, "status_changed")
    if code == "noop":
        assert len(_events(pg, pid)) == before
        return
    assert events[-1]["actor_kind"] == actor and events[-1]["id"] == body["event_id"]
    assert events[-1]["payload"]["to"] == req["status"]
    st = _state(pg, pid)
    assert st is not None and st["status"] == (None if req["status"] == "open" else req["status"])
    assert st["status_source"] == actor and st["version"] == body["version"]
    if req["status"] == "open":
        assert st["reopened_at"] is not None and st["status_reason"] is None


def test_matrix_allowed_list_is_honest(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["vera"]
    _set_state(pg, pid, ("declined", "agent", _CLOSED_2D))
    out = _call_status(pg, pid, _OPEN, "agent", {"last_inbound_at": "now() - interval '3 days'"})
    # From a closed status any closed one; no reopen without a newer inbound.
    assert out["details"]["allowed"] == ["declined", "postponed", "no_response"]
    _set_state(pg, pid, None)
    out = _call_status(pg, pid, _NORESP, "agent", {})
    assert out["details"]["allowed"] == ["declined", "postponed"]


# ── the status route: facts from the card, the mirror, the shape rules ───────

def test_status_route_writes_state_mirror_and_card(people: dict[str, str],
                                                   pg: PgCluster) -> None:
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "declined", "reason": "price",
                          "evidence_msg": {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}},
                    headers=_h())
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["changed"] is True and out["status"]["value"] == "declined"
    assert out["status"]["source"] == "agent" and out["status"]["by"] == "alpha"
    # The primary application mirrors it (source founder until the CHECK
    # grows 'agent'), the older one is untouched.
    row = _q(pg, "select row_to_json(a) from crm_applications a "
                 f"where id = '{fx.APP_ANNA}'")
    assert (row["lead_status"], row["lead_status_source"], row["lead_status_by"]) == (
        "declined", "founder", None)
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_ANNA_OLD}'") == ""
    ev = _events(pg, pid, "status_changed")[-1]
    assert (ev["ref_chat_tg_id"], ev["ref_msg_id"], ev["actor"]) == (fx.TG_ANNA, 3, "alpha")
    assert ev["payload"]["application_id"] == fx.APP_ANNA
    # The card sees it at once.
    card = client.get(f"{_BASE}/persons/{pid}", headers=_h()).json()
    assert card["status"]["value"] == "declined"


def test_status_route_facts(people: dict[str, str], pg: PgCluster) -> None:
    # Gleb paid: no closing.
    r = client.post(f"{_BASE}/persons/{people['gleb']}/status", json=_DECL, headers=_h())
    assert r.status_code == 422 and r.json()["error"]["code"] == "PERSON_BOUGHT"
    # Anna wrote last: «no response» is not hers.
    r = client.post(f"{_BASE}/persons/{people['anna']}/status", json=_NORESP, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRANSITION_NOT_ALLOWED"
    # Ira was closed by the AI on 10.10; a newer DM from her → the agent may reopen.
    ira = people["ira"]
    r = client.post(f"{_BASE}/persons/{ira}/status", json=_OPEN, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRANSITION_NOT_ALLOWED"
    pg.sql(fx.dm_sql(fx.TG_IRA, 10, "lead", "Я снова тут", _ago(hours=1)))
    crm_api._LEADS_CACHE.clear()
    r = client.post(f"{_BASE}/persons/{ira}/status", json=_OPEN, headers=_h())
    assert r.status_code == 200, r.text
    assert pg.value(f"select lead_status from crm_applications where id = '{fx.APP_IRA}'") == ""
    # Boris: the founder declined him (lead_status_by = founder tg) → not the agent's.
    r = client.post(f"{_BASE}/persons/{people['boris']}/status", json=_POST, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "FOUNDER_DECISION"


@pytest.mark.parametrize("body,field", [
    ({"status": "declined", "note": "x"}, "reason"),
    ({"status": "declined", "reason": "other"}, "note"),
    ({"status": "declined", "reason": "price"}, "evidence_msg"),
    ({"status": "postponed", "reason": "not_now"}, "until"),
    ({"status": "postponed", "reason": "not_now", "until": "2020-01-01"}, "until"),
    ({"status": "postponed", "reason": "not_now", "until": "2099-01-01"}, "until"),
    ({"status": "declined", "reason": "price", "note": "x", "until": "2026-12-01"}, "until"),
    ({"status": "open", "reason": "price"}, "reason"),
])
def test_status_shape_rules(people: dict[str, str], body: dict[str, Any], field: str) -> None:
    r = client.post(f"{_BASE}/persons/{people['anna']}/status", json=body, headers=_h())
    assert r.status_code == 400, r.text
    assert r.json()["error"]["details"][0]["loc"] == ["body", field]


def test_status_bought_is_read_only(people: dict[str, str]) -> None:
    r = client.post(f"{_BASE}/persons/{people['anna']}/status", json={"status": "bought"},
                    headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRANSITION_NOT_ALLOWED"


def test_status_unknown_person(people: dict[str, str]) -> None:
    r = client.post(f"{_BASE}/persons/{uuid.uuid4()}/status", json=_DECL, headers=_h())
    assert r.status_code == 404 and r.json()["error"]["code"] == "PERSON_NOT_FOUND"


# ── auto-reopen, AI auto-close, legacy paths → events ─────────────────────

def _note(tg: int, **extra: Any) -> dict[str, Any]:
    return {"items": [{"tg_id": tg, "note": "ИИ-заметка", "temp": "warm", **extra}]}


def test_auto_reopen_on_new_inbound(people: dict[str, str], pg: PgCluster) -> None:
    """Even the founder's decision reopens on a new,
    not closing message; status_changed with actor_kind system."""
    boris = people["boris"]
    fx_backfill(pg)
    at = _ago(minutes=5)
    pg.sql(fx.dm_sql(fx.TG_BORIS, 20, "lead", "А если в рассрочку?", at))
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_BORIS, needs_reply=True, last_lead_msg_at=at),
                    headers=fx.BOT)
    assert r.status_code == 200 and r.json()["updated"] == 1
    st = _state(pg, boris)
    assert st is not None and st["status"] is None and st["status_source"] == "system"
    ev = _events(pg, boris, "status_changed")[-1]
    assert (ev["actor_kind"], ev["payload"]["from"], ev["payload"]["to"]) == (
        "system", "declined", "open")
    row = _q(pg, f"select row_to_json(a) from crm_applications a where id = '{fx.APP_BORIS}'")
    assert row["lead_status"] is None and row["lead_status_reopened_at"] is not None


@pytest.mark.parametrize("extra", [
    {"needs_reply": False},  # a closing ack («спасибо»)
    {},  # the AI did not say: no evidence, no reopen
    {"declined": True},
    {"suggest_status": "declined", "suggest_reason": "price"},
])
def test_no_reopen_on_a_closing_message(people: dict[str, str], pg: PgCluster,
                                        extra: dict[str, Any]) -> None:
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_BORIS, last_lead_msg_at=_ago(minutes=5), **extra),
                    headers=fx.BOT)
    assert r.status_code == 200
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_BORIS}'") == "declined"
    assert _events(pg, people["boris"], "status_changed") == []


def test_no_reopen_on_an_old_message(people: dict[str, str], pg: PgCluster) -> None:
    client.post("/crm/ingest/notes",
                json=_note(fx.TG_BORIS, needs_reply=True,
                           last_lead_msg_at="2026-10-05T12:00:00+00:00"),
                headers=fx.BOT)
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_BORIS}'") == "declined"


def test_auto_reopen_of_a_person_closed_through_the_api(people: dict[str, str],
                                                        pg: PgCluster) -> None:
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status", json=_POST, headers=_h())
    assert r.status_code == 200
    # A claim from the future is clamped to now; the archived message is after it.
    at = _ago(seconds=-60)
    pg.sql(fx.dm_sql(fx.TG_ANNA, 20, "lead", "Я передумала", at))
    client.post("/crm/ingest/notes",
                json=_note(fx.TG_ANNA, needs_reply=True, last_lead_msg_at=at),
                headers=fx.BOT)
    st = _state(pg, pid)
    assert st is not None and st["status"] is None and st["status_source"] == "system"
    assert [e["actor_kind"] for e in _events(pg, pid, "status_changed")] == ["agent", "system"]


TG_REG_ONLY, TG_ORDER_ONLY = 7161, 7162
REG_ONLY = "00000000-0000-4000-8000-0000000ff161"
ORDER_ONLY = "00000000-0000-4000-8000-0000000cc162"


def _founder_closed_without_application(pg: PgCluster, which: str) -> tuple[str, int]:
    """A person with no application at all (a webinar registration or an
    unpaid order with a Telegram id), declined by the founder through /crm/v1."""
    if which == "reg":
        tg = TG_REG_ONLY
        pg.sql(fx.reg_sql(REG_ONLY, name="Регина", email=None, tg=tg,
                          created="2026-10-20T10:00:00+00:00"))
        table, sid = "crm_registrations", REG_ONLY
    else:
        tg = TG_ORDER_ONLY
        pg.sql(fx.order_sql(ORDER_ONLY, email="olga@example.com", tg=tg, application_id=None,
                            status="created", created="2026-10-21T10:00:00+00:00"))
        table, sid = "crm_orders", ORDER_ONLY
    pg.sql("select crm_link_batch(1000, true)")
    pid = pg.value(f"select crm_person_root(person_id) from crm_person_links "
                   f"where source_table = '{table}' and source_id = '{sid}'")
    assert pid and pg.value("select count(*) from crm_person_owners "
                            f"where kind = 'tg_id' and value = '{tg}'") == "1"
    r = client.post(f"{_BASE}/persons/{pid}/status", json={**_DECL, "actor_tg": fx.FOUNDER},
                    headers=_h(_OWNER))
    assert r.status_code == 200 and r.json()["status"]["source"] == "founder", r.text
    return pid, tg


@pytest.mark.parametrize("which", ["reg", "order"])
def test_auto_reopen_of_a_person_without_an_application(people: dict[str, str], pg: PgCluster,
                                                        which: str) -> None:
    """auto-reopen is person-based: a founder-closed registrant / order-only person who
    writes again (a confirmed, not closing message) is open again – one system
    status_changed; the replayed note changes nothing more."""
    pid, tg = _founder_closed_without_application(pg, which)
    at = _ago(seconds=-60)
    pg.sql(fx.dm_sql(tg, 1, "lead", "Хочу всё-таки купить", at))
    for _ in range(2):  # the watcher re-posts the same note: a replay
        r = client.post("/crm/ingest/notes",
                        json=_note(tg, needs_reply=True, last_lead_msg_at=at),
                        headers=fx.BOT)
        assert r.status_code == 200 and r.json()["unknown_tg_ids"] == [tg], r.text
    st = _state(pg, pid)
    assert st is not None and st["status"] is None and st["status_source"] == "system"
    assert st["reopened_at"] is not None
    ev = _events(pg, pid, "status_changed")
    assert [(e["actor_kind"], e["payload"].get("from"), e["payload"]["to"]) for e in ev] == [
        ("founder", "open", "declined"), ("system", "declined", "open")]


@pytest.mark.parametrize("case", ["ack", "old", "unconfirmed", "no_claim"])
def test_no_reopen_of_a_person_without_an_application(people: dict[str, str], pg: PgCluster,
                                                      case: str) -> None:
    """«спасибо» / «ок» (needs_reply false), a message older than the founder's
    decision, a claim the archive does not hold, a note without the message
    time: the person stays closed, no event."""
    pid, tg = _founder_closed_without_application(pg, "reg")
    at = _ago(seconds=-60)
    extra: dict[str, Any] = {"needs_reply": True, "last_lead_msg_at": at}
    if case == "ack":
        pg.sql(fx.dm_sql(tg, 1, "lead", "Спасибо", at))
        extra["needs_reply"] = False
    elif case == "old":
        old = "2026-10-25T10:00:00+00:00"
        pg.sql(fx.dm_sql(tg, 1, "lead", "Подумаю", old))
        extra["last_lead_msg_at"] = old
    elif case == "no_claim":
        pg.sql(fx.dm_sql(tg, 1, "lead", "Вопрос", at))
        extra.pop("last_lead_msg_at")
    r = client.post("/crm/ingest/notes", json=_note(tg, **extra),
                    headers=fx.BOT)
    assert r.status_code == 200, r.text
    st = _state(pg, pid)
    assert st is not None and st["status"] == "declined"
    assert [e["actor_kind"] for e in _events(pg, pid, "status_changed")] == ["founder"]


def test_ai_auto_close_goes_through_the_rpc(people: dict[str, str], pg: PgCluster) -> None:
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_ANNA, suggest_status="declined", suggest_reason="price",
                               last_lead_msg_at="2026-11-06T10:05:00+00:00"),
                    headers=fx.BOT)
    assert r.json()["auto_closed"] == 2
    ev = _events(pg, people["anna"], "status_changed")
    assert len(ev) == 1 and ev[0]["actor_kind"] == "ai" and ev[0]["payload"]["mode"] == "ai"
    st = _state(pg, people["anna"])
    assert st is not None and (st["status"], st["status_source"]) == ("declined", "ai")
    # The founder's status is never overwritten by the AI.
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_BORIS, suggest_status="declined", suggest_reason="other",
                               last_lead_msg_at=_ago(minutes=1)),
                    headers=fx.BOT)
    assert r.json()["auto_closed"] == 0
    assert _events(pg, people["boris"], "status_changed") == []


# ── backfill ────────────────────────────────────────────────────────────────

def fx_backfill(pg: PgCluster) -> dict[str, Any]:
    return _q(pg, f"select crm_backfill({fx.FOUNDER})")


_COUNTS = ("select json_build_object('state', (select count(*) from crm_state), "
           "'events', (select count(*) from crm_events), "
           "'promises', (select count(*) from crm_promises), "
           "'state_md5', (select md5(coalesce(string_agg(s::text, ',' order by person_id), '')) "
           "from crm_state s))")


def test_backfill_twice_changes_nothing_the_second_time(people: dict[str, str],
                                                        pg: PgCluster) -> None:
    pg.sql("update crm_applications set lead_status = 'declined', "
           "lead_status_reason = 'price', lead_status_at = now(), lead_status_by = 42, "
           f"lead_status_source = 'founder' where id = '{fx.APP_ANNA_OLD}'")
    first = fx_backfill(pg)
    assert (first["states"], first["notes"], first["promises"], first["unknown_source"]) == (
        2, 2, 1, 0)
    # Anna: the old application closed by someone else, the primary open – a
    # disagreement for the founder's report, no state for her.
    assert first["divergent"] == {"count": 1, "person_ids": [people["anna"]]}
    assert _state(pg, people["anna"]) is None
    boris, ira = _state(pg, people["boris"]), _state(pg, people["ira"])
    assert boris is not None and (boris["status"], boris["status_source"]) == ("declined",
                                                                             "founder")
    assert ira is not None and ira["status_source"] == "ai"
    assert [e["kind"] for e in _events(pg, people["boris"])] == ["backfilled"]
    promise = _q(pg, "select row_to_json(p) from crm_promises p")
    assert (promise["person_id"], promise["kind"], promise["source"], promise["due_date"]) == (
        people["anna"], "pay", "ai", "2026-11-20")
    assert promise["event_id"] is not None
    counts = _q(pg, _COUNTS)
    second = fx_backfill(pg)
    assert (second["states"], second["notes"], second["promises"]) == (0, 0, 0)
    assert _q(pg, _COUNTS) == counts


def test_backfill_unknown_source(people: dict[str, str], pg: PgCluster) -> None:
    pg.sql("update crm_applications set lead_status_by = 42 "
           f"where id = '{fx.APP_BORIS}'")
    out = fx_backfill(pg)
    assert out["unknown_source"] == 1
    st = _state(pg, people["boris"])
    assert st is not None and st["status_source"] == "unknown"
    # unknown is not founder: the agent may change it.
    r = client.post(f"{_BASE}/persons/{people['boris']}/status", json=_POST, headers=_h())
    assert r.status_code == 200, r.text


# ── notes, tags, next actions, promises, primary contact ─────────────────────

def test_notes_append_only_and_paging(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    ids = []
    for n in range(3):
        r = client.post(f"{_BASE}/persons/{pid}/notes",
                        json={"body": f"заметка {n}", "kind": "objection"}, headers=_h())
        assert r.status_code == 201
        ids.append(r.json()["note_id"])
    r = client.post(f"{_BASE}/persons/{pid}/notes",
                    json={"body": "уточнение", "corrects": ids[0]}, headers=_h())
    assert r.status_code == 201
    r = client.post(f"{_BASE}/persons/{pid}/notes", json={"body": "x", "corrects": 999999},
                    headers=_h())
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOTE_NOT_FOUND"
    page = client.get(f"{_BASE}/persons/{pid}/notes?limit=2", headers=_h()).json()
    assert [i["body"] for i in page["items"]] == ["уточнение", "заметка 2"]
    assert page["items"][0]["corrects"] == ids[0] and page["items"][0]["untrusted_text"]
    nxt = client.get(f"{_BASE}/persons/{pid}/notes?limit=2&before={page['next_before']}",
                     headers=_h()).json()
    assert [i["body"] for i in nxt["items"]] == ["заметка 1", "заметка 0"]
    assert nxt["items"][0]["kind"] == "objection"
    r = pg.sql("delete from crm_events", check=False)
    assert r.returncode != 0 and "append-only" in r.stderr
    r = pg.sql("update crm_events set body = 'x'", check=False)
    assert r.returncode != 0 and "append-only" in r.stderr
    r = client.get(f"{_BASE}/persons/{uuid.uuid4()}/notes", headers=_h())
    assert r.status_code == 404


def test_notes_follow_a_merge(people: dict[str, str], pg: PgCluster) -> None:
    a, v = people["anna"], people["vera"]
    client.post(f"{_BASE}/persons/{v}/notes", json={"body": "до слияния"}, headers=_h())
    pg.sql(f"select crm_person_merge('{a}', '{v}', 'test', 'tester')")
    r = client.get(f"{_BASE}/persons/{a}/notes", headers=_h())
    assert [i["body"] for i in r.json()["items"]] == ["до слияния"]
    r = client.post(f"{_BASE}/persons/{v}/notes", json={"body": "после"}, headers=_h())
    assert r.json()["person_id"] == a


def test_tags(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/tags"
    body = {"add": [{"kind": "pain", "tag": "Продажи"}, {"kind": "custom", "tag": "vip"}]}
    r = client.post(url, json=body, headers=_h())
    assert r.status_code == 200, r.text
    assert [t["tag"] for t in r.json()["added"]] == ["продажи", "vip"]
    assert {(t["tg_id"], t["tag"], t["origin"]) for t in r.json()["tags"]} == {
        (fx.TG_ANNA, "продажи", "manual"), (fx.TG_ANNA, "vip", "manual")}
    r = client.post(url, json=body, headers=_h())  # a repeat is a no-op
    assert r.json()["added"] == []
    r = client.post(url, json={"remove": [{"kind": "custom", "tag": "vip"}]}, headers=_h())
    assert [t["tag"] for t in r.json()["removed"]] == ["vip"]
    assert [e["kind"] for e in _events(pg, pid)] == ["tag_added", "tag_added", "tag_removed"]
    # A person without Telegram is tagged too (no more TAGS_NEED_TG).
    r = client.post(f"{_BASE}/persons/{people['vera']}/tags", json=body, headers=_h())
    assert r.status_code == 200, r.text
    assert {(t["tg_id"], t["tag"]) for t in r.json()["tags"]} == {(None, "продажи"),
                                                                 (None, "vip")}
    r = client.post(url, json={}, headers=_h())
    assert r.status_code == 400


def test_next_actions(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/next-actions"
    r1 = client.post(url, json={"kind": "reply", "text": "ответить про рассрочку",
                                "due_at": _ago(hours=-2)}, headers=_h())
    assert r1.status_code == 201, r1.text
    first = r1.json()["next_action"]
    assert first["state"] == "open" and first["untrusted_text"]
    r2 = client.post(url, json={"kind": "call", "due_at": _ago(days=-3)}, headers=_h())
    assert r2.json()["superseded"] == [first["id"]]
    assert pg.value(f"select state from crm_next_actions where id = {first['id']}") == \
        "superseded"
    assert pg.value("select count(*) from crm_next_actions where state = 'open'") == "1"
    for due, code in ((_ago(hours=1), "DUE_IN_PAST"), (_ago(days=-91), "DUE_TOO_FAR")):
        r = client.post(url, json={"kind": "reply", "due_at": due}, headers=_h())
        assert r.status_code == 422 and r.json()["error"]["code"] == code
    second = r2.json()["next_action"]["id"]
    done = client.patch(f"{_BASE}/next-actions/{second}", json={"state": "done"}, headers=_h())
    assert done.status_code == 200 and done.json()["changed"] is True
    again = client.patch(f"{_BASE}/next-actions/{second}", json={"state": "done"}, headers=_h())
    assert again.json()["changed"] is False
    r = client.patch(f"{_BASE}/next-actions/{second}", json={"state": "cancelled"},
                     headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "NEXT_ACTION_CLOSED"
    r = client.patch(f"{_BASE}/next-actions/999999", json={"state": "done"}, headers=_h())
    assert r.status_code == 404 and r.json()["error"]["code"] == "NEXT_ACTION_NOT_FOUND"
    kinds = [e["kind"] for e in _events(pg, pid)]
    assert kinds == ["next_action_set", "next_action_set", "next_action_done"]


def test_promises(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/promises"
    due = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    r = client.post(url, json={"kind": "pay", "due_date": due, "amount_minor": 222200,
                               "currency": "RUB",
                               "evidence_msg": {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}},
                    headers=_h())
    assert r.status_code == 201, r.text
    p = r.json()["promise"]
    assert (p["kind"], p["amount_minor"], p["state"], p["source"]) == ("pay", 222200, "open",
                                                                      "agent")
    r = client.post(url, json={"kind": "pay", "due_date": due, "amount_minor": 1}, headers=_h())
    assert r.status_code == 400
    r = client.post(url, json={"kind": "decide", "due_date": "2020-01-01"}, headers=_h())
    assert r.status_code == 422 and r.json()["error"]["code"] == "DUE_IN_PAST"
    r = client.patch(f"{_BASE}/promises/{p['id']}", json={"state": "kept"}, headers=_h())
    assert r.status_code == 200 and r.json()["promise"]["state"] == "kept"
    r = client.patch(f"{_BASE}/promises/{p['id']}", json={"state": "broken"}, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "PROMISE_RESOLVED"
    r = client.patch(f"{_BASE}/promises/999999", json={"state": "kept"}, headers=_h())
    assert r.status_code == 404
    ev = _events(pg, pid)
    assert [e["kind"] for e in ev] == ["promise_added", "promise_resolved"]
    assert ev[0]["ref_msg_id"] == 3


def test_primary_contact(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    url = f"{_BASE}/persons/{pid}/primary-contact"
    idem = str(uuid.uuid4())
    body = {"kind": "email", "email": "Anna@Old.Example"}
    r = client.post(url, json=body, headers=_h(idem=idem))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["kind"] == "email" and out["changed"] is True
    assert out["primary"]["email_set"] is True and out["primary"]["tg_id_set"] is False
    # Neither the answer nor its stored replay copy carries the e-mail; the
    # replay is identical.
    assert "anna@" not in r.text.lower()
    assert "anna@" not in pg.value("select coalesce(string_agg(response::text, ''), '') "
                                   "from crm_idempotency").lower()
    again = client.post(url, json=body, headers=_h(idem=idem))
    assert again.headers.get("Idempotent-Replayed") == "true" and again.json() == out
    r = client.post(url, json={"kind": "email", "email": "anna@old.example"}, headers=_h())
    assert r.json()["changed"] is False
    r = client.post(url, json={"kind": "tg", "tg_id": fx.TG_ANNA}, headers=_h())
    assert r.json()["kind"] == "tg"
    assert r.json()["primary"] == {**r.json()["primary"], "email_set": True, "tg_id_set": True}
    for body in ({"kind": "email", "email": "boris@example.com"},
                 {"kind": "tg", "tg_id": fx.TG_BORIS}):
        r = client.post(url, json=body, headers=_h())
        assert r.status_code == 422 and r.json()["error"]["code"] == "CONTACT_NOT_OF_PERSON"
        assert "boris" not in r.text
    ev = _events(pg, pid, "primary_contact_set")
    assert [e["payload"] for e in ev] == [{"kind": "email"}, {"kind": "tg"}]
    assert "anna@" not in json.dumps(_events(pg, pid))
    st = _state(pg, pid)
    assert st is not None and st["primary_email"] == "anna@old.example"


# ── rollback ────────────────────────────────────────────────────────────────


# ── regressions: the person's state is never hidden or overwritten ──────────

def test_ai_closes_nothing_of_a_person_with_a_founder_state(people: dict[str, str],
                                                            pg: PgCluster) -> None:
    r = client.post(f"{_BASE}/persons/{people['anna']}/status",
                    json={**_POST, "actor_tg": fx.FOUNDER}, headers=_h(_OWNER))
    assert r.status_code == 200, r.text
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_ANNA, suggest_status="declined", suggest_reason="price",
                               last_lead_msg_at=_ago(minutes=1)),
                    headers=fx.BOT)
    # The person is the founder's decision: the AI writes nothing – not even the
    # open older application (no AI mirror contradicting the person).
    assert r.json()["auto_closed"] == 0
    assert pg.value(f"select coalesce(lead_status, 'open') from crm_applications "
                    f"where id = '{fx.APP_ANNA_OLD}'") == "open"
    st = _state(pg, people["anna"])
    assert st is not None and (st["status"], st["status_source"]) == ("postponed", "founder")
    assert [e["actor_kind"] for e in _events(pg, people["anna"], "status_changed")] == [
        "founder"]
    r = client.post(f"{_BASE}/persons/{people['anna']}/status", json=_DECL, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "FOUNDER_DECISION"


def test_a_first_write_seeds_the_state_from_the_primary_application(
        people: dict[str, str], pg: PgCluster) -> None:
    """No backfill yet: a next action must not create an empty row that hides
    the founder's 'declined' of Boris."""
    boris = people["boris"]
    r = client.post(f"{_BASE}/persons/{boris}/next-actions",
                    json={"kind": "call", "due_at": _ago(days=-1)}, headers=_h())
    assert r.status_code == 201 and r.json()["version"] == 1
    st = _state(pg, boris)
    assert st is not None and (st["status"], st["status_source"]) == ("declined", "founder")
    assert [e["kind"] for e in _events(pg, boris)] == ["backfilled", "next_action_set"]
    r = client.post(f"{_BASE}/persons/{boris}/status", json=_POST, headers=_h())
    assert r.status_code == 409 and r.json()["error"]["code"] == "FOUNDER_DECISION"
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_BORIS}'") == "declined"
    # Boris is seeded already: the backfill adds only Ira (closed by the AI).
    assert fx_backfill(pg)["states"] == 1


def test_journal_refuses_truncate(people: dict[str, str], pg: PgCluster) -> None:
    for t in ("crm_events cascade", "crm_audit"):
        r = pg.sql(f"truncate {t}", check=False)
        assert r.returncode != 0 and "append-only" in r.stderr, t


def test_idempotency_key_in_progress(people: dict[str, str], pg: PgCluster) -> None:
    import threading
    import time as _time

    key = str(uuid.uuid4())
    hold = threading.Thread(target=pg.sql, args=(
        "begin; select pg_advisory_xact_lock(hashtextextended("
        f"'crm_idem:alpha:{key}', 0)); select pg_sleep(3); commit;",))
    hold.start()
    try:
        _time.sleep(1.0)
        r = client.post(f"{_BASE}/persons/{people['anna']}/notes", json={"body": "x"},
                        headers=_h(idem=key))
        assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS"
    finally:
        hold.join()
    r = client.post(f"{_BASE}/persons/{people['anna']}/notes", json={"body": "x"},
                    headers=_h(idem=key))
    assert r.status_code == 201


# ── ────────────────────────────────────────

# The order statuses the code knows include 'comp'; the schema check does not,
# so the test widens it.
_ALLOW_COMP = """
do $$
declare r record;
begin
  for r in select conname from pg_constraint
            where conrelid = 'public.crm_orders'::regclass and contype = 'c'
              and pg_get_constraintdef(oid) like '%''payment_pending''%'
              and pg_get_constraintdef(oid) not like '%''comp''%'
  loop
    execute format('alter table public.crm_orders drop constraint %I', r.conname);
    alter table public.crm_orders add constraint crm_orders_status_test_check
      check (status in ('created', 'payment_pending', 'paid', 'fulfilled', 'partially_paid',
                        'comp', 'cancelled', 'expired', 'refunded', 'failed'));
  end loop;
end $$;
"""


def _order(pg: PgCluster, app_id: str, status: str, tg: int | None = None) -> str:
    if status == "comp":
        pg.sql(_ALLOW_COMP)
    oid = str(uuid.uuid4())
    paid = "'2026-10-20T11:00:00+00:00'" if status != "created" else "null"
    pg.sql("insert into crm_orders (id, stream, tier, wave, name, email, phone, "
           "amount_minor, client_idempotency_key, bind_tg, application_id, status, "
           f"created_at, paid_at) values ('{oid}', 'main', 'group', 'early', 'Анна', "
           f"'anna@old.example', '', 222200, '{uuid.uuid4()}', {tg or 'null'}, '{app_id}', "
           f"'{status}', '2026-10-20T10:00:00+00:00', {paid});")
    return oid


def test_card_crm_version_is_the_if_match_version(people: dict[str, str], pg: PgCluster,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """A client that read the card can write with its crm_version."""
    pid = people["anna"]
    # The people layer's version moves on its own (merges, identities).
    pg.sql(f"update crm_people set version = 7 where id = '{pid}'")
    card = client.get(f"{_BASE}/persons/{pid}", headers=_h()).json()
    assert (card["version"], card["crm_version"]) == (7, 0)
    url = f"{_BASE}/persons/{pid}/status"
    r = client.post(url, json=_POST, headers=_h(**{"If-Match": f'"{card["crm_version"]}"'}))
    assert r.status_code == 200, r.text
    card2 = client.get(f"{_BASE}/persons/{pid}", headers=_h()).json()
    assert card2["crm_version"] == r.json()["version"] == 1
    assert (card2["status"]["value"], card2["status"]["source"], card2["status"]["by_name"]) == (
        "postponed", "agent", "alpha")
    # The stale card's version → 412; the fresh one passes.
    r = client.post(url, json=_DECL, headers=_h(**{"If-Match": f'"{card["crm_version"]}"'}))
    assert r.status_code == 412 and r.json()["error"]["details"]["version"] == 1
    r = client.post(url, json=_DECL, headers=_h(**{"If-Match": f'"{card2["crm_version"]}"'}))
    assert r.status_code == 200 and r.json()["version"] == 2
    # The list carries the same version.
    items = client.get(f"{_BASE}/persons", params={"limit": 100}, headers=_h()).json()["items"]
    item = next(i for i in items if i["person_id"] == pid)
    assert (item["crm_version"], item["status"], item["status_source"]) == (2, "declined",
                                                                           "agent")
    # Write side off: no CRM version (the table may not exist yet).
    monkeypatch.setattr(settings, "crm_write", False)
    assert client.get(f"{_BASE}/persons/{pid}", headers=_h()).json()["crm_version"] is None


@pytest.mark.parametrize("paid", ["paid", "partially_paid", "comp"])
def test_a_buyer_is_never_closed_by_any_path(people: dict[str, str], pg: PgCluster,
                                             paid: str) -> None:
    """Anna's primary application is unpaid, her older one is paid: no
    path closes the PERSON (the check runs in the RPC under the person lock)."""
    pid = people["anna"]
    _order(pg, fx.APP_ANNA_OLD, paid)
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_ANNA, suggest_status="declined", suggest_reason="price",
                               last_lead_msg_at="2026-11-06T10:05:00+00:00"),
                    headers=fx.BOT)
    assert r.status_code == 200 and r.json()["auto_closed"] == 0
    for key in (_AGENT, _OWNER):
        body = {**_POST, "actor_tg": fx.FOUNDER} if key == _OWNER else _POST
        r = client.post(f"{_BASE}/persons/{pid}/status", json=body, headers=_h(key))
        assert r.status_code == 422 and r.json()["error"]["code"] == "PERSON_BOUGHT", r.text
    # The RPC itself, with facts that say «not bought» (a card read before it).
    out = _q(pg, f"select crm_set_status('{pid}', null, "
                 "'{\"status\": \"declined\", \"reason\": \"price\"}', "
                 "'{\"mode\": \"api\", \"actor\": \"t\", \"actor_kind\": \"founder\", "
                 f"\"founder_tg\": {fx.FOUNDER}, \"facts\": {{\"bought\": false}}}}')")
    assert out["error"] == "PERSON_BOUGHT"
    assert pg.value("select count(*) from crm_applications "
                    "where lead_status is not null and id in "
                    f"('{fx.APP_ANNA}', '{fx.APP_ANNA_OLD}')") == "0"
    assert _events(pg, pid, "status_changed") == []
    st = _state(pg, pid)
    assert st is None or st["status"] is None


def test_an_unpaid_order_does_not_block_closing(people: dict[str, str], pg: PgCluster) -> None:
    _order(pg, fx.APP_ANNA_OLD, "created")
    r = client.post(f"{_BASE}/persons/{people['anna']}/status", json=_POST, headers=_h())
    assert r.status_code == 200, r.text


def _member(pg: PgCluster, order_id: str, *, tg: int | None = None,
            app_id: str | None = None, handle: str | None = None,
            removed: bool = False) -> str:
    mid = str(uuid.uuid4())
    pg.sql("insert into crm_order_members (id, order_id, application_id, tg_id, "
           "tg_username, added_by, removed_at, removed_by) values "
           f"('{mid}', '{order_id}', {fx._lit(app_id)}, {fx._lit(tg)}, {fx._lit(handle)}, "
           f"{fx.FOUNDER}, {'now()' if removed else 'null'}, "
           f"{fx.FOUNDER if removed else 'null'});")
    return mid


def _close_every_path(pid: str) -> list[tuple[str, int, str]]:
    """Try to close Anna (unpaid APP_ANNA) by the AI watcher, an API agent and the founder."""
    out: list[tuple[str, int, str]] = []
    r = client.post("/crm/ingest/notes",
                    json=_note(fx.TG_ANNA, suggest_status="declined", suggest_reason="price",
                               last_lead_msg_at="2026-11-06T10:05:00+00:00"),
                    headers=fx.BOT)
    out.append(("ai", r.status_code, json.dumps(r.json().get("auto_closed"))))
    for name, key in (("agent", _AGENT), ("founder", _OWNER)):
        body = {**_POST, "actor_tg": fx.FOUNDER} if key == _OWNER else _POST
        r = client.post(f"{_BASE}/persons/{pid}/status", json=body, headers=_h(key))
        out.append((name, r.status_code, r.text))
    return out


@pytest.mark.parametrize("via", ["link", "application"])
def test_an_order_member_is_a_buyer_on_every_path(people: dict[str, str], pg: PgCluster,
                                                  via: str) -> None:
    """Anna's applications are unpaid, but she is an ACTIVE member
    of Gleb's paid order – by her own linked member row (tg) or by a row naming
    her application: no path closes the person."""
    pid = people["anna"]
    if via == "link":
        mid = _member(pg, fx.ORDER_GLEB, tg=fx.TG_ANNA)
        pg.sql("select crm_link_batch(1000, true)")
        assert pg.value("select crm_person_root(person_id) from crm_person_links where "
                        f"source_table = 'crm_order_members' and source_id = '{mid}'") == pid
    else:
        # Not linked (the linker has not run): only the application names her.
        _member(pg, fx.ORDER_GLEB, app_id=fx.APP_ANNA, handle="anna_member")
    res = _close_every_path(pid)
    assert [(n, c) for n, c, _ in res] == [("ai", 200), ("agent", 422), ("founder", 422)], res
    assert all("PERSON_BOUGHT" in t for n, _, t in res if n in ("agent", "founder")), res
    assert res[0][2] == "0"
    # The RPC itself, with facts that say «not bought».
    out = _q(pg, f"select crm_set_status('{pid}', null, "
                 "'{\"status\": \"declined\", \"reason\": \"price\"}', "
                 "'{\"mode\": \"api\", \"actor\": \"t\", \"actor_kind\": \"founder\", "
                 f"\"founder_tg\": {fx.FOUNDER}, \"facts\": {{\"bought\": false}}}}')")
    assert out["error"] == "PERSON_BOUGHT"
    assert pg.value("select count(*) from crm_applications "
                    f"where lead_status is not null and id = '{fx.APP_ANNA}'") == "0"
    assert _events(pg, pid, "status_changed") == []


def test_a_removed_or_unpaid_membership_does_not_count(people: dict[str, str],
                                                       pg: PgCluster) -> None:
    pid = people["anna"]
    _member(pg, fx.ORDER_GLEB, tg=fx.TG_ANNA, app_id=fx.APP_ANNA, removed=True)
    unpaid = _order(pg, fx.APP_GLEB, "created")
    _member(pg, unpaid, app_id=fx.APP_ANNA, handle="anna_member")
    pg.sql("select crm_link_batch(1000, true)")
    assert pg.value(f"select crm_bought(array['{pid}'::uuid], null)") == "f"
    r = client.post(f"{_BASE}/persons/{pid}/status", json=_POST, headers=_h())
    assert r.status_code == 200, r.text


def test_backfill_in_batches_equals_one_pass(people: dict[str, str], pg: PgCluster) -> None:
    """A cursor and a limit per call, each batch its own transaction."""
    batches: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        arg = "null" if cursor is None else f"'{cursor}'"
        out = _q(pg, f"select crm_backfill({fx.FOUNDER}, {arg}, 2)")
        batches.append(out)
        cursor = out["next"]
        if cursor is None:
            break
    # 5 application links: 2 + 2 + 1.
    assert [b["batch"] for b in batches] == [2, 2, 1]
    total = {k: sum(b[k] for b in batches) for k in ("states", "notes", "promises")}
    assert total == {"states": 2, "notes": 2, "promises": 1}
    counts = _q(pg, _COUNTS)
    assert fx_backfill(pg)["states"] == 0 and _q(pg, _COUNTS) == counts
    with pytest.raises(Exception):
        pg.sql(f"select crm_backfill({fx.FOUNDER}, null, 0)")
    # No scan casting every application id to text.
    body = pg.value("select pg_get_functiondef('public.crm_primary_application(uuid)'"
                    "::regprocedure)")
    assert "a.id::text" not in body and "source_id::uuid" not in body


def test_card_and_list_read_the_crm_state(people: dict[str, str], pg: PgCluster) -> None:
    """A person without an application (Vera) has a status only in
    crm_state; the agent's close shows the agent (not the mirror's
    'founder'); the primary contact chosen via the API is the card's primary."""
    vera = people["vera"]
    until = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
    r = client.post(f"{_BASE}/persons/{vera}/status",
                    json={"status": "postponed", "reason": "not_now", "until": until},
                    headers=_h())
    assert r.status_code == 200, r.text
    card = client.get(f"{_BASE}/persons/{vera}", headers=_h()).json()
    assert (card["status"]["value"], card["status"]["until"], card["status"]["source"],
            card["status"]["by_name"]) == ("postponed", until, "agent", "alpha")
    items = client.get(f"{_BASE}/persons", params={"limit": 100, "status": "postponed"},
                       headers=_h()).json()["items"]
    assert [(i["person_id"], i["status_until"], i["status_source"]) for i in items] == [
        (vera, until, "agent")]
    anna = people["anna"]
    r = client.post(f"{_BASE}/persons/{anna}/status", json=_DECL, headers=_h())
    assert r.status_code == 200
    assert pg.value(f"select lead_status_source from crm_applications "
                    f"where id = '{fx.APP_ANNA}'") == "founder"  # the CHECK mirror
    card = client.get(f"{_BASE}/persons/{anna}", headers=_h()).json()
    assert (card["status"]["value"], card["status"]["source"], card["status"]["stored"]) == (
        "declined", "agent", "declined")
    # The older e-mail is the one she confirmed.
    emails = [e["value"] for e in card["identity"]["emails"]]
    assert emails[0] != "anna@old.example"
    r = client.post(f"{_BASE}/persons/{anna}/primary-contact",
                    json={"kind": "email", "email": "anna@old.example"}, headers=_h())
    assert r.status_code == 200, r.text
    card = client.get(f"{_BASE}/persons/{anna}", headers=_h()).json()
    assert [(e["value"], e["primary"]) for e in card["identity"]["emails"]][0] == (
        "anna@old.example", True)
    assert sum(e["primary"] for e in card["identity"]["emails"]) == 1
    crm_api._SNAPSHOT_CACHE.clear()
    items = client.get(f"{_BASE}/persons", params={"limit": 100}, headers=_h()).json()["items"]
    assert next(i for i in items if i["person_id"] == anna)["email"] == "anna@old.example"
    r = client.post(f"{_BASE}/persons/{anna}/primary-contact",
                    json={"kind": "tg", "tg_id": fx.TG_ANNA}, headers=_h())
    assert r.status_code == 200
    card = client.get(f"{_BASE}/persons/{anna}", headers=_h()).json()
    assert card["identity"]["telegram"][0]["tg_id"] == fx.TG_ANNA
    assert card["identity"]["telegram"][0]["primary"] is True


def test_replay_answers_the_same_the_next_day(people: dict[str, str], pg: PgCluster,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored answer is looked up before the checks against today."""
    pid = people["anna"]
    today = datetime.now(timezone.utc).date()
    key = str(uuid.uuid4())
    body = {"status": "postponed", "reason": "not_now",
            "until": (today + timedelta(days=1)).isoformat()}
    url = f"{_BASE}/persons/{pid}/status"
    r1 = client.post(url, json=body, headers=_h(idem=key))
    assert r1.status_code == 200, r1.text
    pkey = str(uuid.uuid4())
    pbody = {"kind": "pay", "due_date": today.isoformat()}
    p1 = client.post(f"{_BASE}/persons/{pid}/promises", json=pbody, headers=_h(idem=pkey))
    assert p1.status_code == 201, p1.text
    monkeypatch.setattr(crm_write, "_today", lambda: today + timedelta(days=1))
    r2 = client.post(url, json=body, headers=_h(idem=key))
    assert r2.status_code == 200 and r2.content == r1.content
    assert r2.headers["idempotent-replayed"] == "true"
    p2 = client.post(f"{_BASE}/persons/{pid}/promises", json=pbody, headers=_h(idem=pkey))
    assert p2.status_code == 201 and p2.content == p1.content
    # A new request with those dates is checked against the new day.
    r = client.post(url, json=body, headers=_h())
    assert r.status_code == 400 and r.json()["error"]["details"][0]["loc"] == ["body", "until"]
    r = client.post(f"{_BASE}/persons/{pid}/promises", json=pbody, headers=_h())
    assert r.status_code == 422 and r.json()["error"]["code"] == "DUE_IN_PAST"
    # The same key with another body is still a reuse, before any date check.
    r = client.post(f"{_BASE}/persons/{pid}/promises",
                    json={**pbody, "kind": "decide"}, headers=_h(idem=pkey))
    assert r.status_code == 422 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(_events(pg, pid, "status_changed")) == 1


def test_no_reopen_on_a_forged_fresh_msg_at(people: dict[str, str], pg: PgCluster) -> None:
    """The claimed message time is clamped to now and needs the person's
    own archived message at/after it."""
    boris = people["boris"]
    fx_backfill(pg)
    pg.sql(fx.dm_sql(fx.TG_BORIS, 30, "lead", "старое", _ago(hours=3)))
    for claim in (_ago(minutes=1), _ago(minutes=-60)):
        r = client.post("/crm/ingest/notes",
                        json=_note(fx.TG_BORIS, needs_reply=True, last_lead_msg_at=claim),
                        headers=fx.BOT)
        assert r.status_code == 200
    out = _q(pg, "select crm_inbound(jsonb_build_array("
                 f"'{fx.APP_BORIS}'), now() + interval '1 day', '{{}}')")
    assert out == {"reopened_people": 0, "reopened_applications": 0}
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_BORIS}'") == "declined"
    assert _events(pg, boris, "status_changed") == []
    # Our own (founder) message is no evidence either.
    pg.sql(fx.dm_sql(fx.TG_BORIS, 31, "founder", "Напоминаю", _ago(seconds=10)))
    out = _q(pg, f"select crm_inbound(jsonb_build_array('{fx.APP_BORIS}'), "
                 "now() - interval '1 minute', '{}')")
    assert out["reopened_people"] == 0
    # An application the linker has not seen: its own chat is the evidence.
    app_new = str(uuid.uuid4())
    pg.sql(fx.app_sql(app_new, name="Новый", email="new@example.com", tg=7199,
                      created="2026-10-01T10:00:00+00:00", lead_status="declined",
                      lead_status_reason="price", lead_status_at="2026-10-02T10:00:00+00:00",
                      lead_status_source="founder", lead_status_by=fx.FOUNDER))
    call = (f"select crm_inbound(jsonb_build_array('{app_new}'), "
            "now() - interval '1 minute', '{}')")
    assert _q(pg, call)["reopened_applications"] == 0
    pg.sql(fx.dm_sql(7199, 1, "lead", "Я вернулся", _ago(seconds=5)))
    assert _q(pg, call)["reopened_applications"] == 1
    assert pg.value(f"select lead_status from crm_applications where id = '{app_new}'") == ""


def test_idempotency_purge(people: dict[str, str], pg: PgCluster) -> None:
    pg.sql("insert into crm_idempotency (key_name, idem_key, route, body_sha256, response, "
           f"created_at) values ('alpha', 'old', '-', '{'0' * 64}', '{{}}', "
           "now() - interval '8 days'), "
           f"('alpha', 'new', '-', '{'0' * 64}', '{{}}', now())")
    assert pg.value("select crm_idem_purge()") == "1"
    assert pg.value("select string_agg(idem_key, ',') from crm_idempotency") == "new"


def test_primary_application_compares_times_not_strings() -> None:
    """The newest application by its instant: +03:00 vs Z strings sort wrong."""
    def app(aid: str, created: str) -> dict[str, Any]:
        return {"application_id": aid, "tg_id": None, "created_at": created}

    card = crm_api.PersonCard(
        person_id=str(uuid.uuid4()), requested_person_id=str(uuid.uuid4()),
        identity=crm_api.Identity(), status=crm_api.Status(value="open"),
        temperature=crm_api.Temperature(), manual_note=crm_api.ManualNote(),
        ai=crm_api.Ai(), reply_debt=crm_api.ReplyDebt(), generated_at="x",
        applications=[app("a", "2026-11-01T10:00:00+03:00"),  # 07:00 UTC
                      app("b", "2026-11-01T08:30:00+00:00")])
    assert crm_write._primary_application(card) == "b"


def test_inbound_older_than_the_persons_close_reopens_nothing(people: dict[str, str],
                                                              pg: PgCluster) -> None:
    """The person was closed after the message: neither the person nor an older
    closed application of theirs reopens (no application «newer» than the
    person's decision for a later resync to carry)."""
    pid = people["anna"]
    pg.sql("update crm_applications set lead_status = 'declined', "
           "lead_status_reason = 'price', lead_status_at = '2026-10-02T10:00:00+00:00', "
           f"lead_status_source = 'founder', lead_status_by = 42 where id = '{fx.APP_ANNA_OLD}'")
    at = _ago(minutes=2)
    pg.sql(fx.dm_sql(fx.TG_ANNA, 40, "lead", "Ещё вопрос", at))
    r = client.post(f"{_BASE}/persons/{pid}/status", json=_POST, headers=_h())
    assert r.status_code == 200
    out = _q(pg, f"select crm_inbound(jsonb_build_array('{fx.APP_ANNA}', "
                 f"'{fx.APP_ANNA_OLD}'), '{at}', '{{}}')")
    assert out == {"reopened_people": 0, "reopened_applications": 0}
    assert pg.value(f"select lead_status from crm_applications "
                    f"where id = '{fx.APP_ANNA_OLD}'") == "declined"
    assert fx_backfill(pg)["resynced"] == 0
    st = _state(pg, pid)
    assert st is not None and st["status"] == "postponed"


# ── the journal in the timeline ───────────────────────────────────

def _timeline(pid: str, **params: Any) -> dict[str, Any]:
    r = client.get(f"{_BASE}/persons/{pid}/timeline", params=params, headers=_h(idem=None))
    assert r.status_code == 200, r.text
    return r.json()


def _pages(pid: str, limit: int, **params: Any) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    before = None
    while True:
        query: dict[str, Any] = {"limit": limit, **params}
        if before:
            query["before"] = before
        out = _timeline(pid, **query)
        seen += out["items"]
        before = out["next_cursor"]
        assert bool(before) == out["has_more"]
        if not before:
            return seen


def test_writes_show_up_in_the_timeline(people: dict[str, str], pg: PgCluster) -> None:
    """Vera (a registrant, no application): every write lands in her timeline
    once, as a journal event, newest first."""
    pid = people["vera"]
    due = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    assert client.post(f"{_BASE}/persons/{pid}/notes", json={"body": "Хочет рассрочку",
                                                             "kind": "objection"},
                       headers=_h()).status_code == 201
    assert client.post(f"{_BASE}/persons/{pid}/status", json=_POST,
                       headers=_h()).status_code == 200
    action = client.post(f"{_BASE}/persons/{pid}/next-actions",
                         json={"kind": "call", "due_at": _ago(days=-1)}, headers=_h())
    assert action.status_code == 201, action.text
    promise = client.post(f"{_BASE}/persons/{pid}/promises",
                          json={"kind": "decide", "due_date": due}, headers=_h())
    assert promise.status_code == 201, promise.text
    assert client.patch(f"{_BASE}/next-actions/{action.json()['next_action']['id']}",
                        json={"state": "done"}, headers=_h()).status_code == 200
    items = _timeline(pid, limit=200)["items"]
    journal = [i for i in items if "event_id" in i["data"]]
    assert [(i["kind"], i["type"]) for i in journal] == [
        ("next_action", "done"), ("promise", "added"), ("next_action", "set"),
        ("status", "changed"), ("note", "crm")]
    ids = [i["data"]["event_id"] for i in journal]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == len(ids)
    assert {e["id"] for e in _events(pg, pid)} == set(ids)
    note = journal[-1]
    assert note["text"] == "Хочет рассрочку" and note["untrusted_text"] is True
    assert note["author"] == "agent" and note["data"]["note_kind"] == "objection"
    status = journal[3]
    assert (status["data"]["from"], status["data"]["to"]) == ("open", "postponed")
    assert status["data"]["actor"] == "alpha" and status["untrusted_text"] is False
    assert journal[1]["data"]["promise_id"] == promise.json()["promise"]["id"]
    # The source facts are still there; a kinds filter selects the journal too.
    assert ("source", "webinar") in {(i["kind"], i["type"]) for i in items}
    only = _timeline(pid, kinds="promise,next_action")["items"]
    assert [(i["kind"], i["type"]) for i in only] == [
        ("next_action", "done"), ("promise", "added"), ("next_action", "set")]


def test_timeline_journal_never_repeats_a_mirrored_fact(people: dict[str, str],
                                                       pg: PgCluster) -> None:
    """Anna: the backfill's note events, the API decision mirrored on her
    application and the legacy note path are each one timeline item; an old
    note only the journal keeps is listed."""
    pid = people["anna"]
    fx_backfill(pg)
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "declined", "reason": "price",
                          "evidence_msg": {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}},
                    headers=_h())
    assert r.status_code == 200, r.text
    items = _timeline(pid, limit=200)["items"]
    notes = [(i["type"], i["text"]) for i in items if i["kind"] == "note"]
    # The notes of both applications (facts, also in the journal): each once.
    assert sorted(notes) == sorted([("manual", "Позвонить после 18"),
                                    ("manual", "Старая заметка")])
    statuses = [i for i in items if i["kind"] == "status"]
    assert [(i["type"], i["data"]["status"]) for i in statuses] == [("closed", "declined")]
    keys = [(i["kind"], i["type"], i["at"], i["data"].get("event_id")) for i in items]
    assert len(keys) == len(set(keys))


def _status_items(pid: str) -> list[dict[str, Any]]:
    return [i for i in _timeline(pid, limit=200)["items"] if i["kind"] == "status"]


_EVIDENCE = {"evidence_msg": {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}}


def _shift_event(pg: PgCluster, event_id: int, interval: str) -> None:
    """Moves a journal event back in time (the journal is append-only: the
    trigger is bypassed for this session only)."""
    pg.sql("set session_replication_role = replica; "
           f"update crm_events set created_at = created_at - interval '{interval}' "
           f"where id = {int(event_id)}")


def test_timeline_keeps_a_decision_seconds_before_the_current_one(people: dict[str, str],
                                                                 pg: PgCluster) -> None:
    """Declined «price», 2 s later declined «other». The application
    shows the second decision; the first one is history, never folded into
    it – a mirror matches the reason and the until too."""
    pid = people["anna"]
    first = client.post(f"{_BASE}/persons/{pid}/status",
                        json={"status": "declined", "reason": "price", **_EVIDENCE},
                        headers=_h())
    assert first.status_code == 200, first.text
    _shift_event(pg, first.json()["event_id"], "2 seconds")
    second = client.post(f"{_BASE}/persons/{pid}/status",
                         json={"status": "declined", "reason": "other", "note": "передумала",
                               **_EVIDENCE},
                         headers=_h())
    assert second.status_code == 200, second.text
    statuses = _status_items(pid)
    assert [(i["type"], i["data"]["reason"]) for i in statuses] == [
        ("closed", "other"), ("changed", "price")]
    assert statuses[0]["data"]["event_id"] == second.json()["event_id"]
    assert statuses[1]["data"]["event_id"] == first.json()["event_id"]


def test_timeline_close_reopen_close_lists_each_decision_once(people: dict[str, str],
                                                              pg: PgCluster) -> None:
    """Close → reopen → close. The application keeps its last
    reopening stamp next to the current close: the reopening event is that
    stamp's decision (matched regardless of the current status) – each decision
    once, on every page size."""
    pid = people["anna"]
    close1 = client.post(f"{_BASE}/persons/{pid}/status", json={**_DECL, **_EVIDENCE},
                         headers=_h())
    assert close1.status_code == 200, close1.text
    _shift_event(pg, close1.json()["event_id"], "10 minutes")
    reopen = client.post(f"{_BASE}/persons/{pid}/status",
                         json={**_OPEN, "actor_tg": fx.FOUNDER}, headers=_h(_OWNER))
    assert reopen.status_code == 200, reopen.text
    _shift_event(pg, reopen.json()["event_id"], "5 minutes")
    pg.sql("update crm_applications set lead_status_reopened_at = "
           f"lead_status_reopened_at - interval '5 minutes' where id = '{fx.APP_ANNA}'")
    close2 = client.post(f"{_BASE}/persons/{pid}/status",
                         json={"status": "declined", "reason": "other", "note": "передумала",
                               **_EVIDENCE},
                         headers=_h())
    assert close2.status_code == 200, close2.text
    statuses = _status_items(pid)
    assert [(i["type"], i["data"].get("event_id")) for i in statuses] == [
        ("closed", close2.json()["event_id"]), ("reopened", reopen.json()["event_id"]),
        ("changed", close1.json()["event_id"])]
    assert statuses[1]["data"]["actor_kind"] == "founder"
    full = _timeline(pid, limit=200)["items"]
    for limit in (1, 2, 3):
        assert _pages(pid, limit) == full, limit


def test_timeline_mirrored_status_keeps_the_agents_attribution(people: dict[str, str],
                                                               pg: PgCluster) -> None:
    """The agent's status write mirrored on the application (stored
    there as «founder», the CHECK): the one timeline item keeps the
    journal's actor, actor kind, source and evidence."""
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "declined", "reason": "price",
                          "evidence_msg": {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}},
                    headers=_h())
    assert r.status_code == 200, r.text
    statuses = _status_items(pid)
    assert [i["type"] for i in statuses] == ["closed"]
    data = statuses[0]["data"]
    assert (data["actor"], data["actor_kind"], data["source"]) == ("alpha", "agent", "agent")
    assert data["event_id"] == r.json()["event_id"]
    assert data["ref"] == {"chat_tg_id": fx.TG_ANNA, "msg_id": 3}
    assert (data["status"], data["reason"], data["application_id"]) == (
        "declined", "price", fx.APP_ANNA)


def test_timeline_journal_cursor_on_equal_timestamps(people: dict[str, str],
                                                     pg: PgCluster) -> None:
    """Events of one instant with a DM message and a fact of that instant: a
    stable order, every page boundary splits them without a gap or a repeat."""
    pid = people["anna"]
    at = "2026-11-05T09:30:00+00:00"  # Anna's DM 2 and nothing else of hers
    pg.sql("insert into crm_events (person_id, kind, actor, actor_kind, body, payload, "
           "created_at) select '" + pid + "', 'note_added', 'alpha', 'agent', 'н' || g, "
           f"'{{}}'::jsonb, '{at}' from generate_series(1, 5) g;"
           "insert into crm_events (person_id, kind, actor, actor_kind, payload, "
           f"created_at) values ('{pid}', 'tag_added', 'alpha', 'agent', "
           f"'{{\"kind\": \"custom\", \"tag\": \"vip\"}}', '{at}');")
    pg.sql("update crm_applications set terms_sent_at = "
           f"'{at}' where id = '{fx.APP_ANNA}'")
    full = _timeline(pid, limit=200)["items"]
    same = [i for i in full if i["at"] == at]
    assert [(i["kind"], i["type"]) for i in same] == [
        ("dm", "message"), ("touch", "terms_sent"), ("tag", "added"), *[("note", "crm")] * 5]
    for limit in (1, 2, 3, 7):
        assert _pages(pid, limit) == full, limit
    assert _pages(pid, 2, kinds="note,tag") == [i for i in full if i["kind"] in ("note", "tag")]


def test_timeline_journal_pages_past_a_long_run_of_mirrors(people: dict[str, str],
                                                           pg: PgCluster) -> None:
    """Many journal mirrors of Anna's current note in a row (all dropped) before
    an older real note: paging with any limit still reaches it – no round cap
    skips the journal."""
    pid = people["anna"]
    at = pg.value(f"select manual_note_at from crm_applications where id = '{fx.APP_ANNA}'")
    body = pg.value(f"select manual_note from crm_applications where id = '{fx.APP_ANNA}'")
    pg.sql("insert into crm_events (person_id, kind, actor, actor_kind, body, payload, "
           f"created_at) select '{pid}', 'note_added', 'founder', 'founder', "
           f"'{body}', jsonb_build_object('source', 'manual_note', 'application_id', "
           f"'{fx.APP_ANNA}'), '{at}' from generate_series(1, 20);"
           "insert into crm_events (person_id, kind, actor, actor_kind, body, payload, "
           f"created_at) values ('{pid}', 'note_added', 'alpha', 'agent', 'давняя', "
           "'{}', '2026-09-01T00:00:00+00:00');")
    full = _timeline(pid, limit=200)["items"]
    assert [i["text"] for i in full if i["kind"] == "note"].count(body) == 1
    assert "давняя" in [i["text"] for i in full]
    for limit in (1, 2):
        assert _pages(pid, limit) == full, limit
    # «event» (kinds not mapped yet) next to a mapped kind loses nothing either.
    only = _pages(pid, 1, kinds="note,event")
    assert only == [i for i in full if i["kind"] in ("note", "event")]


def test_timeline_backfill_without_a_decision_time_is_listed(people: dict[str, str],
                                                             pg: PgCluster) -> None:
    """Boris's application says declined without a lead_status_at: no
    application fact, so the backfill's event is the only trace of it."""
    pg.sql(f"update crm_applications set lead_status_at = null where id = '{fx.APP_BORIS}'")
    fx_backfill(pg)
    statuses = [i for i in _timeline(people["boris"])["items"] if i["kind"] == "status"]
    assert [(i["type"], i["data"]["status"]) for i in statuses] == [("backfilled", "declined")]


def test_timeline_journal_free_text_is_untrusted(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    assert client.post(f"{_BASE}/persons/{pid}/tags", json={"add": [{"kind": "custom",
                                                                    "tag": "vip"}]},
                       headers=_h()).status_code == 200
    tag = next(i for i in _timeline(pid)["items"] if i["kind"] == "tag")
    assert tag["data"]["tag"] == "vip" and tag["untrusted_text"] is True
