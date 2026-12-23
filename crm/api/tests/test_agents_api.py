"""The agent registry over HTTP: /crm/v1/agents* (keys, assignments, metrics). The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app import crm_agents, crm_api, crm_contacts, crm_http, crm_keys, crm_write, db
from app.config import settings
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_agents.read_router)
app.include_router(crm_agents.write_router)
app.include_router(crm_write.router)
app.include_router(crm_contacts.router)
app.include_router(crm_api.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_FOUNDER = "crmkey_test_owner_secret"       # crm:read + crm:founder (owner-screen)
_READER = "crmkey_test_reader_secret"       # crm:read only
_WRITER = "crmkey_test_writer_secret"       # crm:read + crm:write (no crm:contact)
_ALPHA = "crmkey_test_alpha_secret"     # an env key named like an agent
_HEX64 = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _h(key: str = _FOUNDER) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _code(r: Any) -> str | None:
    return r.json().get("error", {}).get("code") if r.status_code >= 400 else None


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_contacts", True)
    monkeypatch.setattr(settings, "crm_keys",
                        f"owner-screen:{_sha(_FOUNDER)}:crm:read|crm:founder,"
                        f"reader:{_sha(_READER)}:crm:read,"
                        f"writer:{_sha(_WRITER)}:crm:read|crm:write,"
                        f"alpha:{_sha(_ALPHA)}:crm:read|crm:write|crm:contact")
    monkeypatch.setattr(settings, "founder_tg_id", fx.FOUNDER)
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    crm_api._OPENAPI_CACHE.clear()
    crm_keys._LOOKUP_CACHE.clear()


@pytest.fixture
def people(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    pg.sql("set session_replication_role = replica; truncate crm_agent_log, "
           "crm_agent_assignments, crm_agents cascade; "
           "set session_replication_role = origin;")
    ids = fx.seed(pg)
    pg.sql("update crm_applications set last_founder_msg_at = '2026-11-05T09:30:00+00:00' "
           f"where id = '{fx.APP_ANNA}'")
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield ids


def _create(name: str = "seller", key: str = _FOUNDER, **over: Any) -> Any:
    body = {"name": name, "owner": "alpha", "host": "app-host",
            "purpose": "ответы лидам в ЛС", **over}
    return client.post(f"{_BASE}/agents", json=body, headers=_h(key))


def _issue(name: str = "seller", key: str = _FOUNDER, **over: Any) -> Any:
    body = {"scopes": ["crm:read"], **over}
    return client.post(f"{_BASE}/agents/{name}/keys", json=body, headers=_h(key))


def _revoke(name: str, key_name: str, key: str = _FOUNDER) -> Any:
    return client.post(f"{_BASE}/agents/{name}/keys/{key_name}/revoke", headers=_h(key))


def _assign(name: str, version: str, key: str = _FOUNDER, **over: Any) -> Any:
    body = {"skills": [{"name": "sales-dm", "version": version}],
            "rules": [{"ref": "rules/sales.md"}, {"ref": "rules/offers/main.yaml"}],
            **over}
    return client.put(f"{_BASE}/agents/{name}/assignment", json=body, headers=_h(key))


# ── flags ──────────────────────────────────────────────────────────


def test_flags_off_every_route_is_404(people: dict[str, str],
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", False)
    calls = [client.get(f"{_BASE}/agents", headers=_h()),
             client.get(f"{_BASE}/agents/seller", headers=_h()),
             client.get(f"{_BASE}/agents/seller/metrics", headers=_h()),
             client.get(f"{_BASE}/agents:metrics", headers=_h()),
             _create(), _issue(), _revoke("seller", "seller"), _assign("seller", "1"),
             client.patch(f"{_BASE}/agents/seller", json={"status": "paused"}, headers=_h())]
    assert [r.status_code for r in calls] == [404] * len(calls)
    assert people and _HEX64.search(" ".join(r.text for r in calls)) is None


def test_write_flag_off_keeps_reads_and_hides_writes(people: dict[str, str],
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_write", False)
    r = client.get(f"{_BASE}/agents", headers=_h(_READER))
    assert r.status_code == 200, r.text
    # The key table is read with the write flag off too.
    assert r.json()["table_keys_active"] is True
    for call in (_create(), _issue(), _revoke("seller", "seller"), _assign("seller", "1"),
                 client.patch(f"{_BASE}/agents/seller", json={"status": "paused"},
                              headers=_h())):
        assert call.status_code == 404 and _code(call) == "NOT_FOUND", call.text


def test_write_flag_off_table_keys_work_and_revocation_wins(people: dict[str, str],
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """CRM_WRITE off (the rollback) gates the writes only – a table-issued
    key keeps reading, an env key revoked through the registry stays revoked."""
    assert _create("seller").status_code == 201 and _create("alpha").status_code == 201
    issued = _issue("seller")
    assert issued.status_code == 201, issued.text
    table_key = issued.json()["key"]
    assert _revoke("alpha", "alpha").status_code == 200
    monkeypatch.setattr(settings, "crm_write", False)
    crm_keys.invalidate_lookups()
    assert client.get(f"{_BASE}/persons/{people['anna']}",
                      headers=_h(table_key)).status_code == 200
    r = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(_ALPHA))
    assert r.status_code == 401 and _code(r) == "KEY_REVOKED"
    listed = client.get(f"{_BASE}/agents", headers=_h(_READER)).json()
    alpha = next(a for a in listed["agents"] if a["name"] == "alpha")
    assert {k["source"]: k["state"] for k in alpha["keys"]} == {"table": "revoked",
                                                                  "env": "overridden"}


# ── crm:founder is never an agent key's ─────────────────────────────────


def test_agent_key_with_founder_scope_is_refused_every_founder_action(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """An env key holding crm:founder whose name is a registered agent's
    loses the scope – registry writes, override, founder decisions all 403."""
    plain_env = settings.crm_keys
    founder_env = plain_env.replace(
        "alpha:" + _sha(_ALPHA) + ":crm:read|crm:write|crm:contact",
        "alpha:" + _sha(_ALPHA) + ":crm:read|crm:write|crm:contact|crm:founder")
    monkeypatch.setattr(settings, "crm_keys", founder_env)
    # Not an agent yet: a founder key (it registers the agent «seller»), and no
    # agent takes its name while it holds the scope.
    assert _create("seller", key=_ALPHA).status_code == 201
    r = _create("alpha")
    assert r.status_code == 409 and _code(r) == "FOUNDER_KEY_NAME"
    # The agent registered before the env key got the scope (CRM_KEYS is
    # edited outside the DB): the env key is an agent key now.
    monkeypatch.setattr(settings, "crm_keys", plain_env)
    assert _create("alpha").status_code == 201          # by the founder proxy
    monkeypatch.setattr(settings, "crm_keys", founder_env)
    crm_keys.invalidate_lookups()
    pid = people["boris"]
    calls = {
        "create": _create("other", key=_ALPHA),
        "issue": _issue("seller", key=_ALPHA),
        "revoke": _revoke("seller", "seller", key=_ALPHA),
        "assign": _assign("seller", "1", key=_ALPHA),
        "patch": client.patch(f"{_BASE}/agents/seller", json={"status": "paused"},
                              headers=_h(_ALPHA)),
        "override": client.post(f"{_BASE}/persons/{pid}/contact-events",
                                json={"channel": "founder_dm", "purpose": "reply",
                                      "text_sha256": _sha("x"), "override": True,
                                      "override_reason": "ночью можно"},
                                headers={**_h(_ALPHA), "Idempotency-Key": str(uuid.uuid4())}),
        "decision": client.post(f"{_BASE}/persons/{pid}/status",
                                json={"status": "declined", "reason": "price",
                                      "actor_tg": fx.FOUNDER},
                                headers={**_h(_ALPHA), "Idempotency-Key": str(uuid.uuid4())}),
    }
    for what, r in calls.items():
        assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE", (what, r.text)
    # Its own scopes stay: it still reads.
    assert client.get(f"{_BASE}/persons/{pid}", headers=_h(_ALPHA)).status_code == 200
    # The founder proxy (a key of nobody) keeps every founder action.
    assert _create("other").status_code == 201


def test_no_agent_under_the_name_of_a_founder_key(people: dict[str, str]) -> None:
    r = _create("owner-screen")
    assert r.status_code == 409 and _code(r) == "FOUNDER_KEY_NAME", r.text
    # The founder proxy still answers as the founder.
    assert _create("seller").status_code == 201


# ── registry reads, env keys ───────────────────────────────


def test_registry_shows_env_keys_with_source_env(people: dict[str, str]) -> None:
    assert _create("alpha").status_code == 201
    r = client.get(f"{_BASE}/agents", headers=_h(_READER))
    assert r.status_code == 200, r.text
    body = r.json()
    assert r.headers["cache-control"] == "no-store"
    alpha = next(a for a in body["agents"] if a["name"] == "alpha")
    env = [k for k in alpha["keys"] if k["source"] == "env"]
    assert len(env) == 1
    assert env[0] == {"name": "alpha", "source": "env", "sha256_prefix": _sha(_ALPHA)[:8],
                      "scopes": ["crm:contact", "crm:read", "crm:write"],
                      "flags": {"read": True, "write": True, "contact": True, "founder": False},
                      "issued_at": None, "expires_at": None, "revoked_at": None, "note": None,
                      "state": "active"}
    other = {k["name"]: k for k in body["unregistered_keys"]}
    assert set(other) == {"owner-screen", "reader", "writer"}
    assert other["reader"]["flags"] == {"read": True, "write": False, "contact": False,
                                        "founder": False}
    assert all(k["source"] == "env" and k["issued_at"] is None for k in other.values())
    # The env key still answers (before and after the registry lists it).
    assert client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(_ALPHA)).status_code == 200


def test_agent_card_and_unknown_agent(people: dict[str, str]) -> None:
    _create("seller")
    r = client.get(f"{_BASE}/agents/seller", headers=_h(_READER))
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["agent"]["name"] == "seller" and card["agent"]["status"] == "active"
    assert card["agent"]["purpose"] == "ответы лидам в ЛС"
    assert [x["kind"] for x in card["log"]] == ["agent_created"]
    assert card["log"][0]["actor"] == "owner-screen"
    assert card["log"][0]["actor_sha8"] == _sha(_FOUNDER)[:8]
    missing = client.get(f"{_BASE}/agents/nobody", headers=_h(_READER))
    assert missing.status_code == 404 and _code(missing) == "AGENT_NOT_FOUND"
    bad = client.get(f"{_BASE}/agents/Bad%20Name", headers=_h(_READER))
    assert bad.status_code == 400
    assert _create("seller").status_code == 409


def test_reads_need_a_key_with_crm_read(people: dict[str, str]) -> None:
    assert client.get(f"{_BASE}/agents").status_code == 401
    assert client.get(f"{_BASE}/agents", headers=_h("nope")).status_code == 401


# ── issue / revoke ──────────────────────────────────────


def test_issue_shows_the_key_once_and_stores_its_sha256(people: dict[str, str],
                                                        pg: PgCluster) -> None:
    _create("seller")
    r = _issue("seller", scopes=["crm:read", "crm:write"], note="первый ключ",
               key_name="seller-main")
    assert r.status_code == 201, r.text
    out = r.json()
    key = out["key"]
    assert key.startswith("crmkey_") and len(key) >= 40
    assert out["key_name"] == "seller-main" and out["sha256_prefix"] == _sha(key)[:8]
    assert out["scopes"] == ["crm:read", "crm:write"]
    assert out["flags"] == {"read": True, "write": True, "contact": False, "founder": False}
    assert r.headers["cache-control"] == "no-store"
    assert pg.value("select key_sha256 from crm_api_keys where name = 'seller-main'") \
        == _sha(key)
    assert pg.value(f"select count(*) from crm_api_keys where key_sha256 = '{key}'") == "0"
    # The key works at once, the GETs never show it again.
    card = client.get(f"{_BASE}/agents/seller", headers=_h(key))
    assert card.status_code == 200
    assert key not in card.text and key not in client.get(f"{_BASE}/agents", headers=_h()).text
    assert card.json()["agent"]["keys"][0]["state"] == "active"
    log = [x for x in card.json()["log"] if x["kind"] == "key_issued"]
    assert log[0]["key_name"] == "seller-main" and log[0]["key_sha8"] == _sha(key)[:8]


def test_issue_revoke_then_the_old_key_is_401(people: dict[str, str]) -> None:
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    assert client.get(f"{_BASE}/agents", headers=_h(key)).status_code == 200
    r = _revoke("seller", "seller")
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True and r.json()["revoked_at"]
    started = time.monotonic()
    while True:
        after = client.get(f"{_BASE}/agents", headers=_h(key))
        if after.status_code == 401 or time.monotonic() - started > crm_keys._LOOKUP_TTL:
            break
        time.sleep(0.2)
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"
    assert time.monotonic() - started <= crm_keys._LOOKUP_TTL
    assert _revoke("seller", "seller").json()["changed"] is False
    assert _code(_revoke("seller", "nope")) == "KEY_NOT_FOUND"
    kinds = [x["kind"] for x in client.get(f"{_BASE}/agents/seller", headers=_h()).json()["log"]]
    assert kinds == ["key_revoked", "key_issued", "agent_created"]


def test_revoke_an_env_key_through_the_registry(people: dict[str, str]) -> None:
    _create("alpha")
    assert client.get(f"{_BASE}/agents", headers=_h(_ALPHA)).status_code == 200
    r = _revoke("alpha", "alpha")
    assert r.status_code == 200 and r.json()["source"] == "env", r.text
    after = client.get(f"{_BASE}/agents", headers=_h(_ALPHA))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"


def test_issue_revoke_assign_need_crm_founder(people: dict[str, str]) -> None:
    _create("seller")
    for key in (_READER, _WRITER, _ALPHA):
        for call in (_create("other", key), _issue("seller", key), _revoke("seller", "x", key),
                     _assign("seller", "1.0.0", key),
                     client.patch(f"{_BASE}/agents/seller", json={"status": "paused"},
                                  headers=_h(key))):
            assert call.status_code == 403 and _code(call) == "FORBIDDEN_SCOPE", call.text


@pytest.mark.parametrize("scopes", [[], ["crm:read", "crm:root"], ["crm:pii"]])
def test_issue_refuses_empty_or_unknown_scopes(people: dict[str, str],
                                               scopes: list[str]) -> None:
    _create("seller")
    r = _issue("seller", scopes=scopes)
    assert r.status_code == 422 and _code(r) == "SCOPES_INVALID", r.text


def test_issue_to_unknown_or_retired_agent(people: dict[str, str]) -> None:
    assert _code(_issue("nobody")) == "AGENT_NOT_FOUND"
    _create("old")
    r = client.patch(f"{_BASE}/agents/old", json={"status": "retired"}, headers=_h())
    assert r.status_code == 200 and r.json()["status"] == "retired", r.text
    assert _code(_issue("old")) == "AGENT_RETIRED"
    # A retired agent keeps its (empty) metrics row when asked for by name.
    m = client.get(f"{_BASE}/agents/old/metrics", headers=_h(_READER))
    assert m.status_code == 200 and m.json()["rows"][0]["agent"] == "old", m.text
    # An env key's name is never taken by a new key.
    _create("writer")
    assert _issue("writer").json()["key_name"] == "writer-2"
    assert _code(_issue("writer", key_name="reader")) == "KEY_NAME_TAKEN"


def test_no_full_key_or_sha256_in_any_answer_log_or_audit(
        people: dict[str, str], pg: PgCluster, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    texts: list[str] = []
    texts.append(_create("seller").text)
    issued = _issue("seller", scopes=["crm:read", "crm:write"])
    key = issued.json()["key"]
    texts.append(issued.text)
    texts.append(_assign("seller", "3.0.0").text)
    for path in ("/agents", "/agents/seller", "/agents/seller/metrics", "/agents:metrics"):
        texts.append(client.get(f"{_BASE}{path}", headers=_h()).text)
    texts.append(_revoke("seller", "seller").text)
    texts.append(client.get(f"{_BASE}/agents", headers=_h(key)).text)
    for text in texts:
        assert _HEX64.search(text) is None, text
    assert sum(key in t for t in texts) == 1            # the issue answer only
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert key not in logs and _HEX64.search(logs) is None
    audit = pg.value("select coalesce(json_agg(a), '[]') from crm_audit a")
    journal = pg.value("select coalesce(json_agg(l), '[]') from crm_agent_log l")
    for stored in (audit, journal):
        assert key not in stored and _HEX64.search(stored) is None


# ── assignment ────────────────────────────────────────────────


def test_assign_read_replace_two_journal_rows(people: dict[str, str]) -> None:
    _create("seller")
    r = _assign("seller", "3.0.0", overrides={"window_end": "17:00"})
    assert r.status_code == 200, r.text
    assert r.json()["skill_version"] == "sales-dm@3.0.0"
    card = client.get(f"{_BASE}/agents/seller", headers=_h(_READER)).json()
    assert card["agent"]["assignment"]["skills"] == [{"name": "sales-dm", "version": "3.0.0"}]
    assert card["agent"]["assignment"]["overrides"] == {"window_end": "17:00"}
    assert _assign("seller", "3.1.0").status_code == 200
    card = client.get(f"{_BASE}/agents/seller", headers=_h(_READER)).json()
    sets = [x for x in card["log"] if x["kind"] == "assignment_set"]
    assert [x["payload"]["skill_version"] for x in sets] == ["sales-dm@3.1.0", "sales-dm@3.0.0"]
    assert all(x["actor"] == "owner-screen" and x["at"] for x in sets)
    assert len(card["assignments"]) == 2 and card["assignments"][1]["superseded_at"]


def test_assign_override_that_widens_is_refused(people: dict[str, str]) -> None:
    _create("seller")
    r = _assign("seller", "3.0.0", overrides={"window_start": "08:00"})
    assert r.status_code == 422 and _code(r) == "OVERRIDE_WIDENS", r.text
    assert r.json()["error"]["details"] == {"field": "window_start"}
    bad = _assign("seller", "3.0.0", overrides={"night_mode": True})
    assert bad.status_code == 400
    assert client.get(f"{_BASE}/agents/seller", headers=_h()).json()["agent"]["assignment"] is None


# ── metrics ───────────────────────────────────────


def test_metrics_period_defaults_and_bounds(people: dict[str, str],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    # The cast's messages are dated 2026-11-05/06: pin the metrics clock so the
    # default 7-day window always contains them (a real clock drifts past it).
    now = datetime(2026, 11, 6, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(crm_agents, "_now", lambda: now)
    _create("seller")
    r = client.get(f"{_BASE}/agents/seller/metrics", headers=_h(_READER))
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["period"]["days"] == 7 and m["group_by"] is None
    # The cast's founder-account DM messages nobody marked «mine»: the
    # «unknown» row, never the founder's.
    assert {(x["agent"], x["actor_kind"]) for x in m["rows"]} == {
        ("seller", "agent"), ("founder", "founder"), ("unknown", "unknown")}
    assert m["payment_data"] is False and m["link_data"] is False
    seller = next(x for x in m["rows"] if x["agent"] == "seller")
    assert seller["funnel"]["payment"] is None and seller["funnel"]["link"] is None
    too_long = client.get(f"{_BASE}/agents/seller/metrics", headers=_h(_READER), params={
        "from": (now - timedelta(days=91)).isoformat(), "to": now.isoformat()})
    assert too_long.status_code == 422 and _code(too_long) == "PERIOD_TOO_LONG"
    ok90 = client.get(f"{_BASE}/agents:metrics", headers=_h(_READER), params={
        "from": (now - timedelta(days=90)).isoformat(), "to": now.isoformat(),
        "group_by": "skill_version"})
    assert ok90.status_code == 200 and ok90.json()["group_by"] == "skill_version", ok90.text
    for params in ({"from": now.isoformat(), "to": (now - timedelta(days=1)).isoformat()},
                   {"from": "2026-11-01T00:00:00"},                  # no time zone
                   {"group_by": "model"}, {"bogus": "1"}):
        bad = client.get(f"{_BASE}/agents/seller/metrics", headers=_h(_READER), params=params)
        assert bad.status_code == 400, (params, bad.text)
    unknown = client.get(f"{_BASE}/agents/nobody/metrics", headers=_h(_READER))
    assert unknown.status_code == 404 and _code(unknown) == "AGENT_NOT_FOUND"


# ── scopes are separate flags ──────────────────────────────────────


def test_read_write_contact_are_separate_scopes(people: dict[str, str]) -> None:
    note = client.post(f"{_BASE}/persons/{people['anna']}/notes", json={"body": "x"},
                       headers={**_h(_READER), "Idempotency-Key": str(uuid.uuid4())})
    assert note.status_code == 403 and _code(note) == "FORBIDDEN_SCOPE"
    reserve = client.post(f"{_BASE}/persons/{people['anna']}/contact-events",
                          json={"channel": "founder_dm", "purpose": "reply",
                                "text_sha256": _sha("hi")},
                          headers={**_h(_WRITER), "Idempotency-Key": str(uuid.uuid4())})
    assert reserve.status_code == 403 and _code(reserve) == "FORBIDDEN_SCOPE"


# ── onboarding end to end, by an agent, no UI, no SQL ─────────────


def test_onboarding_issue_assign_run_metrics(people: dict[str, str]) -> None:
    started = time.monotonic()
    # 1. The founder's agent registers the new agent and issues its key.
    assert _create("autoreply", purpose="ответ за 10 минут").status_code == 201
    issued = _issue("autoreply", scopes=["crm:read", "crm:write", "crm:contact"])
    assert issued.status_code == 201, issued.text
    key = issued.json()["key"]
    # 2. Skills and rules.
    assert _assign("autoreply", "3.1.0").status_code == 200
    # 3. The agent starts with its key and reads its own profile.
    me = client.get(f"{_BASE}/agents/autoreply", headers=_h(key))
    assert me.status_code == 200
    assert me.json()["agent"]["assignment"]["skill_version"] == "sales-dm@3.1.0"
    # …and answers Anna (she wrote last): reserve → send → finish.
    res = client.post(f"{_BASE}/persons/{people['anna']}/contact-events",
                      json={"channel": "founder_dm", "purpose": "reply",
                            "text_sha256": _sha("Здравствуйте, Анна")},
                      headers={**_h(key), "Idempotency-Key": str(uuid.uuid4())})
    assert res.status_code == 201, res.text
    done = client.patch(f"{_BASE}/contact-events/{res.json()['contact_event_id']}",
                        json={"state": "sent"},
                        headers={**_h(key), "Idempotency-Key": str(uuid.uuid4())})
    assert done.status_code == 200, done.text
    # 4. The metrics show the agent's row, by its skill version too.
    m = client.get(f"{_BASE}/agents/autoreply/metrics", headers=_h(key),
                   params={"group_by": "skill_version"})
    assert m.status_code == 200, m.text
    row = next(x for x in m.json()["rows"] if x["agent"] == "autoreply")
    assert row["registered"] is True and row["skill_version"] == "sales-dm@3.1.0"
    assert row["sends"]["sent"] == 1 and row["writes"] >= 2   # reserved + sent
    assert time.monotonic() - started <= 60


# ── OpenAPI (the contract for the MCP tools) ─────────────────────────────────


def test_openapi_documents_the_agent_routes(people: dict[str, str]) -> None:
    doc = client.get(f"{_BASE}/openapi.json", headers=_h(_READER)).json()
    ops = {("/crm/v1/agents", "get"): "crm:read",
           ("/crm/v1/agents", "post"): "crm:founder",
           ("/crm/v1/agents:metrics", "get"): "crm:read",
           ("/crm/v1/agents/{name}", "get"): "crm:read",
           ("/crm/v1/agents/{name}", "patch"): "crm:founder",
           ("/crm/v1/agents/{name}/metrics", "get"): "crm:read",
           ("/crm/v1/agents/{name}/keys", "post"): "crm:founder",
           ("/crm/v1/agents/{name}/keys/{key_name}/revoke", "post"): "crm:founder",
           ("/crm/v1/agents/{name}/assignment", "put"): "crm:founder"}
    for (path, method), scope in ops.items():
        op = doc["paths"][path][method]
        assert op["x-required-scope"] == scope, (path, method)
    issue = doc["paths"]["/crm/v1/agents/{name}/keys"]["post"]
    ref = issue["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert set(doc["components"]["schemas"][ref.rsplit("/", 1)[1]]["properties"]) == {
        "scopes", "key_name", "expires_at", "note"}
    assert "once" in issue["description"]
    assert json.dumps(doc).count("Idempotency-Key") >= 1


# ── ─────────────────────────


def _delay_first_lookup(monkeypatch: pytest.MonkeyPatch, after_read: Any = None
                        ) -> tuple[asyncio.Event, asyncio.Event]:
    """The first ``crm_key_lookup`` of the test reads the DB, then waits for
    ``gate`` (a lookup in flight); ``read`` is set once it has read."""
    real = db.crm_people_rpc
    read, gate = asyncio.Event(), asyncio.Event()
    state = {"held": False}

    async def slow(fn: str, params: dict[str, Any]) -> Any:
        out = await real(fn, params)
        if fn == "crm_key_lookup" and not state["held"]:
            state["held"] = True
            if after_read is not None:
                after_read()
            read.set()
            await gate.wait()
        return out

    monkeypatch.setattr(db, "crm_people_rpc", slow)
    return read, gate


async def test_revoke_beats_a_lookup_in_flight(people: dict[str, str],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup that read the key before the revoke and finishes after it
    is neither cached nor trusted: re-read, the key is 401 at once."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    crm_keys._LOOKUP_CACHE.clear()
    read, gate = _delay_first_lookup(monkeypatch)
    flight = asyncio.create_task(crm_keys.resolve(f"Bearer {key}"))
    await asyncio.wait_for(read.wait(), 10)
    assert _revoke("seller", "seller").status_code == 200
    gate.set()
    found, code = await asyncio.wait_for(flight, 10)
    assert found is None and code == "KEY_REVOKED"
    again, code = await crm_keys.resolve(f"Bearer {key}")
    assert again is None and code == "KEY_REVOKED"


async def test_cache_age_counts_from_the_request_start(people: dict[str, str], pg: PgCluster,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Another worker revokes (no invalidation here): the answer of a slow lookup
    is reused at most _LOOKUP_TTL s from the start of its request, not its end."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    crm_keys._LOOKUP_CACHE.clear()
    now = [1000.0]
    monkeypatch.setattr(crm_keys, "_clock", lambda: now[0])

    def slow_read() -> None:
        now[0] = 1004.0                      # the read took 4 s

    read, gate = _delay_first_lookup(monkeypatch, slow_read)
    gate.set()
    found, _ = await crm_keys.resolve(f"Bearer {key}")
    assert found is not None and found.name == "seller"
    # Revoked by another process: only the DB knows.
    pg.sql("select crm_agent_revoke_key('seller', 'seller', '{}'::jsonb, "
           "'{\"actor\": \"other-worker\"}'::jsonb)")
    now[0] = 1000.0 + crm_keys._LOOKUP_TTL + 0.5
    found, code = await crm_keys.resolve(f"Bearer {key}")
    assert found is None and code == "KEY_REVOKED"


def test_issue_of_crm_founder_is_refused(people: dict[str, str]) -> None:
    """crm:founder is never issued through the API (422 SCOPE_NOT_ISSUABLE);
    agent:* scopes are."""
    _create("seller")
    r = _issue("seller", scopes=["crm:read", "crm:founder"])
    assert r.status_code == 422 and _code(r) == "SCOPE_NOT_ISSUABLE", r.text
    assert r.json()["error"]["details"] == {"scopes": ["crm:founder"]}
    ok = _issue("seller", scopes=["agent:notes:write", "agent:dm-archive:write"])
    assert ok.status_code == 201, ok.text
    log = client.get(f"{_BASE}/agents/seller", headers=_h()).json()["log"]
    assert [x["kind"] for x in log] == ["key_issued", "agent_created"]


def test_retire_revokes_the_keys_at_once_pause_keeps_them(people: dict[str, str]) -> None:
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    assert client.get(f"{_BASE}/agents", headers=_h(key)).status_code == 200   # cached
    paused = client.patch(f"{_BASE}/agents/seller", json={"status": "paused"}, headers=_h())
    assert paused.status_code == 200 and paused.json()["keys_revoked"] == []
    assert client.get(f"{_BASE}/agents", headers=_h(key)).status_code == 200
    retired = client.patch(f"{_BASE}/agents/seller", json={"status": "retired"}, headers=_h())
    assert retired.status_code == 200 and retired.json()["keys_revoked"] == ["seller"]
    after = client.get(f"{_BASE}/agents", headers=_h(key))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"
    log = client.get(f"{_BASE}/agents/seller", headers=_h()).json()["log"]
    assert [x["kind"] for x in log][:2] == ["key_revoked", "agent_updated"]


def test_assignment_skill_version_length_boundary(people: dict[str, str]) -> None:
    """Two valid skills joined as name@version,… : 200 chars pass, 201 → 422
    (never a check violation / 503)."""
    _create("seller")
    v40 = "1" + "0" * 39
    first = {"name": "a" * 64, "version": v40}

    def put(second_name_len: int) -> Any:
        body = {"skills": [first, {"name": "b" * second_name_len, "version": v40}]}
        return client.put(f"{_BASE}/agents/seller/assignment", json=body, headers=_h())

    ok = put(53)
    assert ok.status_code == 200 and len(ok.json()["skill_version"]) == 200, ok.text
    long = put(54)
    assert long.status_code == 422 and _code(long) == "VALIDATION_ERROR", long.text
    assert long.json()["error"]["details"] == {"field": "skills", "max_length": 200}


def test_unanswered_debts_match_debts(people: dict[str, str], pg: PgCluster,
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """The metrics' unanswered_over_10m
    (every row + unassigned) equals the archive-proven reply debts of /debts
    (unanswered_inbound > 0) that the watcher did not ack
    (watcher_says_no_reply false), on the same data and clock."""
    now = "2026-11-06T12:00:00+00:00"
    monkeypatch.setattr(crm_api, "_now", lambda: datetime.fromisoformat(now))
    # Anna (the cast): wrote at 10:05, owed since. Boris: answered in the same
    # second (msg_id order). Gleb: «спасибо», the watcher bound «no reply» to it.
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Сколько стоит?", "2026-11-06T11:00:00+00:00")
           + fx.dm_sql(fx.TG_BORIS, 11, "founder", "Цена на сайте", "2026-11-06T11:00:00+00:00")
           + fx.dm_sql(fx.TG_GLEB, 9, "founder", "Ссылка на запись", "2026-11-06T08:00:00+00:00")
           + fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", "2026-11-06T09:00:00+00:00"))
    pg.sql("update crm_applications set last_lead_msg_at = '2026-11-06T09:00:00+00:00', "
           "last_founder_msg_at = '2026-11-06T08:00:00+00:00', last_sender = 'lead', "
           "ai_needs_reply = false, ai_needs_reply_inbound_msg_id = 10, "
           "ai_needs_reply_inbound_at = '2026-11-06T09:00:00+00:00' "
           f"where id = '{fx.APP_GLEB}'")
    pg.sql("insert into crm_reply_verdicts (tg_id, inbound_msg_id, needs_reply) values "
           f"({fx.TG_GLEB}, 10, false)")
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=10", headers=_h(_READER))
    assert d.status_code == 200, d.text
    items = d.json()["items"]
    gleb = [i for i in items if i["person_id"] == people["gleb"]]
    assert gleb and gleb[0]["watcher_says_no_reply"] is True
    owed = sorted(i["person_id"] for i in items
                  if i["unanswered_inbound"] > 0 and not i["watcher_says_no_reply"])
    assert owed == [people["anna"]]
    m = json.loads(pg.value("select crm_agent_metrics('2026-11-05T12:00:00+00:00', "
                            f"'{now}', null, null, '{now}')::text"))
    total = sum(r["debts"]["unanswered_over_10m"] for r in m["rows"]) \
        + m["unassigned"]["unanswered_over_10m"]
    assert total == len(owed)


# ── ────────────────


def _clocked_lookups(monkeypatch: pytest.MonkeyPatch, during: Any = None) -> list[str]:
    """Every ``crm_key_lookup`` reads the DB, then runs ``during(n)`` (n: the
    1-based number of the read) before answering. Returns the list of reads."""
    real = db.crm_people_rpc
    reads: list[str] = []

    async def rpc(fn: str, params: dict[str, Any]) -> Any:
        out = await real(fn, params)
        if fn == "crm_key_lookup":
            reads.append(fn)
            if during is not None:
                during(len(reads))
        return out

    monkeypatch.setattr(db, "crm_people_rpc", rpc)
    return reads


async def test_lookup_answered_after_14_s_is_never_trusted(people: dict[str, str], pg: PgCluster,
                                                           monkeypatch: pytest.MonkeyPatch
                                                           ) -> None:
    """A lookup that read «active» and answered 14 s later (another worker
    revoked meanwhile) is older than _LOOKUP_TTL: read again → KEY_REVOKED."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    crm_keys._LOOKUP_CACHE.clear()
    now = [1000.0]
    monkeypatch.setattr(crm_keys, "_clock", lambda: now[0])

    def slow(n: int) -> None:
        if n == 1:
            pg.sql("select crm_agent_revoke_key('seller', 'seller', '{}'::jsonb, "
                   "'{\"actor\": \"other-worker\"}'::jsonb)")
            now[0] = 1014.0

    reads = _clocked_lookups(monkeypatch, slow)
    found, code = await crm_keys.resolve(f"Bearer {key}")
    assert found is None and code == "KEY_REVOKED"
    assert len(reads) == 2


@pytest.mark.parametrize(("age", "reads_expected"), [(4.999, 1), (5.0, 2)])
async def test_lookup_age_boundary(people: dict[str, str], monkeypatch: pytest.MonkeyPatch,
                                   age: float, reads_expected: int) -> None:
    """An answer read in 4.999 s authorises and is cached; one of exactly
    _LOOKUP_TTL (5 s) is read again."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    crm_keys._LOOKUP_CACHE.clear()
    now = [1000.0]
    monkeypatch.setattr(crm_keys, "_clock", lambda: now[0])

    def slow(n: int) -> None:
        if n == 1:
            now[0] += age

    reads = _clocked_lookups(monkeypatch, slow)
    found, _ = await crm_keys.resolve(f"Bearer {key}")
    assert found is not None and found.name == "seller"
    assert len(reads) == reads_expected


async def test_three_invalidations_fail_closed(people: dict[str, str],
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """A revoke on this process during every one of the _LOOKUP_TRIES reads →
    503 CRM_UNAVAILABLE, never the last (invalidated) answer; nothing cached."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    crm_keys._LOOKUP_CACHE.clear()
    reads = _clocked_lookups(monkeypatch, lambda n: crm_keys.invalidate_lookups())
    with pytest.raises(crm_keys.AppError) as err:
        await crm_keys.resolve(f"Bearer {key}")
    assert err.value.status_code == 503 and err.value.code == "CRM_UNAVAILABLE"
    assert len(reads) == crm_keys._LOOKUP_TRIES
    assert crm_keys._LOOKUP_CACHE == {}
    # Over HTTP: the same 503, never a 200.
    r = client.get(f"{_BASE}/agents", headers=_h(key))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE"


async def test_lookup_outage_never_falls_back_to_the_env_key(people: dict[str, str],
                                                             monkeypatch: pytest.MonkeyPatch
                                                             ) -> None:
    """A failed lookup is a 503 – also for a key that the env holds."""
    async def down(fn: str, params: dict[str, Any]) -> Any:
        import httpx
        raise httpx.ConnectError("down")

    monkeypatch.setattr(db, "crm_people_rpc", down)
    with pytest.raises(crm_keys.AppError) as err:
        await crm_keys.resolve(f"Bearer {_FOUNDER}")
    assert err.value.status_code == 503 and err.value.code == "CRM_UNAVAILABLE"


async def test_two_worker_caches_bound_by_the_ttl(people: dict[str, str],
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Worker B (its own cache) keeps a key revoked on worker A for less than
    _LOOKUP_TTL from the start of B's read: 4.999 s accepted, 5 s → 401."""
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    now = [1000.0]
    monkeypatch.setattr(crm_keys, "_clock", lambda: now[0])
    cache_a: dict[Any, Any] = {}
    cache_b: dict[Any, Any] = {}
    monkeypatch.setattr(crm_keys, "_LOOKUP_CACHE", cache_b)
    found, _ = await crm_keys.resolve(f"Bearer {key}")
    assert found is not None and cache_b
    monkeypatch.setattr(crm_keys, "_LOOKUP_CACHE", cache_a)
    assert _revoke("seller", "seller").status_code == 200
    monkeypatch.setattr(crm_keys, "_LOOKUP_CACHE", cache_b)
    now[0] = 1004.999
    found, _ = await crm_keys.resolve(f"Bearer {key}")
    assert found is not None
    now[0] = 1005.0
    found, code = await crm_keys.resolve(f"Bearer {key}")
    assert found is None and code == "KEY_REVOKED"


@pytest.mark.parametrize("route", ["revoke", "retire"])
def test_revoke_committed_but_answer_lost_still_invalidates(people: dict[str, str],
                                                           monkeypatch: pytest.MonkeyPatch,
                                                           route: str) -> None:
    """The revoke / retire RPC committed but its answer was lost (503): this
    process still drops its cached lookups – the key is 401 at once."""
    import httpx
    _create("seller")
    key = _issue("seller", scopes=["crm:read"]).json()["key"]
    assert client.get(f"{_BASE}/agents", headers=_h(key)).status_code == 200   # cached
    real = db.crm_people_rpc

    async def lossy(fn: str, params: dict[str, Any]) -> Any:
        out = await real(fn, params)
        if fn in ("crm_agent_revoke_key", "crm_agent_update"):
            raise httpx.ReadTimeout("answer lost")
        return out

    monkeypatch.setattr(db, "crm_people_rpc", lossy)
    if route == "revoke":
        r = _revoke("seller", "seller")
    else:
        r = client.patch(f"{_BASE}/agents/seller", json={"status": "retired"}, headers=_h())
    assert r.status_code == 503
    monkeypatch.setattr(db, "crm_people_rpc", real)
    after = client.get(f"{_BASE}/agents", headers=_h(key))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"


def test_founder_delegates_a_scope_it_does_not_hold(people: dict[str, str],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """crm:founder delegates any non-founder scope
    (DELEGABLE_SCOPES) – the caller's own operational scopes do not bound it. A
    founder-only caller ({crm:read, crm:founder}) issues agent:dm-archive:write, yet
    cannot call that route itself; the issued key cannot issue / revoke."""
    monkeypatch.setattr(settings, "crm_agent_api_enabled", True)
    tags = FastAPI()
    register_error_handlers(tags)

    @tags.post("/tags")
    async def _tags(caller: Any = Depends(
            crm_http.require_scope(crm_keys.SCOPE_DM_ARCHIVE_WRITE))) -> dict[str, str]:
        return {"key": caller.name}

    tc = TestClient(tags, raise_server_exceptions=False)
    assert crm_keys.SCOPE_DM_ARCHIVE_WRITE in crm_agents.DELEGABLE_SCOPES
    assert crm_keys.SCOPE_FOUNDER not in crm_agents.DELEGABLE_SCOPES
    _create("tagger")
    r = _issue("tagger", scopes=["agent:dm-archive:write"])
    assert r.status_code == 201, r.text
    issued = r.json()["key"]
    assert r.json()["scopes"] == ["agent:dm-archive:write"]          # exactly the requested
    own = tc.post("/tags", headers=_h(_FOUNDER))
    assert own.status_code == 403 and _code(own) == "FORBIDDEN_SCOPE"
    assert tc.post("/tags", headers=_h(issued)).json() == {"key": "tagger"}
    # The issued key is no founder: no issue, no revoke, no registry read.
    for call in (_issue("tagger", key=issued), _revoke("tagger", "tagger", key=issued),
                 client.get(f"{_BASE}/agents", headers=_h(issued))):
        assert call.status_code == 403 and _code(call) == "FORBIDDEN_SCOPE", call.text


def test_issue_needs_the_founder_scope_and_scopes_stay_separate(people: dict[str, str]) -> None:
    """A read-only or a writer key cannot issue (403); crm:founder → 422
    SCOPE_NOT_ISSUABLE; a crm:contact key neither reads nor writes."""
    _create("seller")
    for k in (_READER, _WRITER):
        r = _issue("seller", key=k, scopes=["crm:read"])
        assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE"
    r = _issue("seller", scopes=["crm:founder"])
    assert r.status_code == 422 and _code(r) == "SCOPE_NOT_ISSUABLE"
    contact = _issue("seller", scopes=["crm:contact"]).json()["key"]
    read = client.get(f"{_BASE}/agents", headers=_h(contact))
    assert read.status_code == 403 and _code(read) == "FORBIDDEN_SCOPE"
    write = _create("other", key=contact)
    assert write.status_code == 403 and _code(write) == "FORBIDDEN_SCOPE"


@pytest.mark.parametrize("how", ["retire", "create_retired"])
def test_retirement_revokes_a_legacy_key_at_once(people: dict[str, str], pg: PgCluster,
                                                 how: str) -> None:
    """A key stored by hand before (no agent link, the agent's name)
    is the agent's: retirement – or registering it as retired – revokes it, and
    this process answers 401 KEY_REVOKED at once (the cached lookup dropped)."""
    secret = "crmkey_legacy_seller_secret"
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('seller', '{_sha(secret)}', '{{crm:read}}')")
    assert client.get(f"{_BASE}/agents", headers=_h(secret)).status_code == 200   # cached
    if how == "retire":
        _create("seller")
        r = client.patch(f"{_BASE}/agents/seller", json={"status": "retired"}, headers=_h())
        assert r.status_code == 200 and r.json()["keys_revoked"] == ["seller"], r.text
    else:
        r = _create("seller", status="retired")
        assert r.status_code == 201 and r.json()["keys_revoked"] == ["seller"], r.text
    after = client.get(f"{_BASE}/agents", headers=_h(secret))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"
    log = client.get(f"{_BASE}/agents/seller", headers=_h()).json()["log"]
    revoked = [x for x in log if x["kind"] == "key_revoked"]
    assert len(revoked) == 1 and revoked[0]["key_name"] == "seller"
    assert revoked[0]["payload"] == {"source": "table", "reason": "agent_retired"}


def test_unanswered_debts_match_debts_ambiguity_stamps_boundary(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    """The metrics' debts equal the archive-
    proven, unacknowledged /debts reply debts aged >= 10 minutes, counted in
    people – with Anna writing in two chats in the same latest second (an ack
    bound to one is ambiguous: owed), Boris answered only by the watcher's
    outbound stamp (no debt), Gleb acknowledged (no debt) and Ira exactly 10
    minutes old (owed)."""
    now = "2026-11-06T12:00:00+00:00"
    monkeypatch.setattr(crm_api, "_now", lambda: datetime.fromisoformat(now))
    pg.sql(f"insert into crm_person_owners (kind, value, person_id, basis) values "
           f"('tg_id', '202', '{people['anna']}', 'manual')")
    # Anna: the cast's 10:05 message 3 + a message in chat 202 of that second;
    # the ack is bound to message 3.
    pg.sql(fx.dm_sql(202, 5, "lead", "А где ссылка?", "2026-11-06T10:05:00+00:00"))
    pg.sql("update crm_applications set ai_needs_reply = false, "
           "ai_needs_reply_inbound_msg_id = 3 "
           f"where id = '{fx.APP_ANNA}'")
    # Boris: wrote at 11:00, the watcher stamped our answer at 11:01.
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Сколько стоит?", "2026-11-06T11:00:00+00:00"))
    pg.sql("update crm_applications set last_lead_msg_at = '2026-11-06T11:00:00+00:00', "
           "last_founder_msg_at = '2026-11-06T11:01:00+00:00' "
           f"where id = '{fx.APP_BORIS}'")
    # Gleb: «спасибо», bound.
    pg.sql(fx.dm_sql(fx.TG_GLEB, 9, "founder", "Ссылка", "2026-11-06T08:00:00+00:00")
           + fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", "2026-11-06T09:00:00+00:00"))
    pg.sql("update crm_applications set last_lead_msg_at = '2026-11-06T09:00:00+00:00', "
           "last_founder_msg_at = '2026-11-06T08:00:00+00:00', ai_needs_reply = false, "
           f"ai_needs_reply_inbound_msg_id = 10 where id = '{fx.APP_GLEB}'")
    # Ira: exactly 10 minutes ago.
    pg.sql(fx.dm_sql(fx.TG_IRA, 5, "lead", "Вопрос", "2026-11-06T11:50:00+00:00"))
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=10", headers=_h(_READER))
    assert d.status_code == 200, d.text
    items = d.json()["items"]
    owed = sorted(i["person_id"] for i in items
                  if i["unanswered_inbound"] > 0 and not i["watcher_says_no_reply"])
    assert owed == sorted([people["anna"], people["ira"]]), items
    m = json.loads(pg.value("select crm_agent_metrics('2026-11-05T12:00:00+00:00', "
                            f"'{now}', null, null, '{now}')::text"))
    total = sum(r["debts"]["unanswered_over_10m"] for r in m["rows"]) \
        + m["unassigned"]["unanswered_over_10m"]
    assert total == len(owed)


def test_patch_of_a_retired_agent_drops_the_cache_of_what_it_revokes(
        people: dict[str, str], pg: PgCluster) -> None:
    """A PATCH of a retired agent (owner only) still revokes a
    legacy key of its name found later – and this process refuses it at once."""
    _create("seller", status="retired")
    secret = "crmkey_late_legacy_secret"
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('seller', '{_sha(secret)}', '{{crm:read}}')")
    assert client.get(f"{_BASE}/agents", headers=_h(secret)).status_code == 200   # cached
    r = client.patch(f"{_BASE}/agents/seller", json={"owner": "owner"}, headers=_h())
    assert r.status_code == 200 and r.json()["keys_revoked"] == ["seller"], r.text
    after = client.get(f"{_BASE}/agents", headers=_h(secret))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"


def test_patch_of_a_retired_agent_with_a_lost_answer_drops_the_cache(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    """A PATCH without status of an already retired agent
    commits (SQL revokes a legacy key of its name found later) but its answer is
    lost (503): this process still drops its cached lookups – the key is 401."""
    import httpx
    _create("seller", status="retired")
    secret = "crmkey_late_lost_legacy_secret"
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('seller', '{_sha(secret)}', '{{crm:read}}')")
    assert client.get(f"{_BASE}/agents", headers=_h(secret)).status_code == 200   # cached
    real = db.crm_people_rpc

    async def lossy(fn: str, params: dict[str, Any]) -> Any:
        out = await real(fn, params)
        if fn == "crm_agent_update":
            raise httpx.ReadTimeout("answer lost")
        return out

    monkeypatch.setattr(db, "crm_people_rpc", lossy)
    r = client.patch(f"{_BASE}/agents/seller", json={"owner": "owner"}, headers=_h())
    assert r.status_code == 503
    monkeypatch.setattr(db, "crm_people_rpc", real)
    after = client.get(f"{_BASE}/agents", headers=_h(secret))
    assert after.status_code == 401 and _code(after) == "KEY_REVOKED"


# ── The origin of an unlogged outbound ──────────────────────────────────


def _unlogged_hand_reply(pg: PgCluster) -> None:
    """A founder-account message to Boris that no permit claims → one
    ``unlogged_outbound`` row (the reconciliation)."""
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Сколько стоит?", "2026-11-06T11:00:00+00:00")
           + fx.dm_sql(fx.TG_BORIS, 11, "founder", "Цена на сайте", "2026-11-06T11:02:00+00:00"))
    msgs = [{"chat_tg_id": fx.TG_BORIS, "msg_id": 11, "author": "founder",
             "sent_at": "2026-11-06T11:02:00+00:00", "text_sha256": _sha("Цена на сайте")}]
    pg.sql(f"select crm_reconcile('{json.dumps(msgs)}'::jsonb, '{{}}'::jsonb)")
    assert pg.value("select count(*) from crm_unlogged where resolved_at is null") == "1"


def _mine(key: str = _FOUNDER, msg: int = 11) -> Any:
    return client.post(f"{_BASE}/unlogged-outbound/{fx.TG_BORIS}/{msg}/mine", headers=_h(key))


def test_owner_marks_an_unlogged_outbound_as_mine(people: dict[str, str], pg: PgCluster,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _unlogged_hand_reply(pg)
    now = "2026-11-06T12:00:00+00:00"
    period = {"from": "2026-11-06T00:00:00+00:00", "to": now}
    monkeypatch.setattr(crm_agents, "_now", lambda: datetime.fromisoformat(now))
    m = client.get(f"{_BASE}/agents:metrics", params=period, headers=_h(_READER)).json()
    rows = {r["agent"]: r for r in m["rows"]}
    assert rows["unknown"]["actor_kind"] == "unknown"
    unknown_sent = rows["unknown"]["sends"]["sent"]
    assert unknown_sent >= 1 and rows["founder"]["sends"]["sent"] == 0
    # The /debts item names the message; the owner's key marks it.
    d = client.get(f"{_BASE}/debts?kinds=unlogged_outbound", headers=_h(_READER)).json()
    item = next(i for i in d["items"] if i["kind"] == "unlogged_outbound")
    assert (item["chat_tg_id"], item["msg_id"]) == (fx.TG_BORIS, 11)
    r = _mine()
    assert r.status_code == 200, r.text
    assert r.json()["origin"] == "owner" and r.json()["changed"] is True
    assert r.json()["person_id"] == people["boris"]
    assert _mine().json()["changed"] is False
    d = client.get(f"{_BASE}/debts?kinds=unlogged_outbound", headers=_h(_READER)).json()
    assert not [i for i in d["items"] if i["kind"] == "unlogged_outbound"]
    m = client.get(f"{_BASE}/agents:metrics", params=period, headers=_h(_READER)).json()
    rows = {r["agent"]: r for r in m["rows"]}
    # Boris's message moved from «unknown» to the founder.
    assert rows["founder"]["sends"]["sent"] == 1
    assert rows.get("unknown", {"sends": {"sent": 0}})["sends"]["sent"] == unknown_sent - 1
    assert _mine(msg=12).status_code == 404 and _code(_mine(msg=12)) == "UNLOGGED_NOT_FOUND"


def test_mark_mine_needs_the_founder_key_of_no_agent(people: dict[str, str], pg: PgCluster,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _unlogged_hand_reply(pg)
    # No founder scope: 403.
    for key in (_READER, _WRITER, _ALPHA):
        r = _mine(key)
        assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE", (key, r.text)
    # crm:founder on a key named like a registered agent: still 403.
    assert _create("alpha").status_code == 201
    monkeypatch.setattr(settings, "crm_keys", settings.crm_keys.replace(
        "crm:read|crm:write|crm:contact", "crm:read|crm:write|crm:contact|crm:founder"))
    crm_keys.invalidate_lookups()
    r = _mine(_ALPHA)
    assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE", r.text
    assert pg.value("select origin from crm_unlogged") == "unknown"


def test_agent_metrics_of_a_name_unknown_is_not_the_unknown_row(people: dict[str, str],
                                                               pg: PgCluster) -> None:
    _unlogged_hand_reply(pg)
    r = client.get(f"{_BASE}/agents/unknown/metrics", headers=_h(_READER),
                   params={"from": "2026-11-06T00:00:00+00:00",
                           "to": "2026-11-06T12:00:00+00:00"})
    assert r.status_code == 404 and _code(r) == "AGENT_NOT_FOUND", r.text


# ── ─────

_RACER = "crmkey_test_racer_secret"         # an unlinked crm:contact|crm:founder row


def _reserve(key: str, person: str) -> int:
    res = client.post(f"{_BASE}/persons/{person}/contact-events",
                      json={"channel": "founder_dm", "purpose": "reply",
                            "text_sha256": _sha("Здравствуйте")},
                      headers={**_h(key), "Idempotency-Key": str(uuid.uuid4())})
    assert res.status_code == 201, res.text
    return int(res.json()["contact_event_id"])


def _fail(event_id: int, key: str) -> Any:
    return client.patch(f"{_BASE}/contact-events/{event_id}", json={"state": "failed"},
                        headers={**_h(key), "Idempotency-Key": str(uuid.uuid4())})


async def test_f1_a_stale_founder_lookup_never_finishes_another_keys_permit(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: worker B cached
    ``agent: false`` for an unlinked crm:contact|crm:founder key «racer»; the
    agent «racer» committed next to it (the race of base stored here past
    the checks); within B's cache window a PATCH {"state": "failed"} of ANOTHER
    key's reserved contact event carries founder_scope true – the DB rechecks
    the caller and answers 404, the reservation unchanged."""
    _create("seller")
    seller = _issue("seller", scopes=["crm:read", "crm:contact"]).json()["key"]
    event_id = _reserve(seller, people["anna"])
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('racer', '{_sha(_RACER)}', '{{crm:read,crm:contact,crm:founder}}')")
    cache_b: dict[Any, Any] = {}
    monkeypatch.setattr(crm_keys, "_LOOKUP_CACHE", cache_b)
    found, _ = await crm_keys.resolve(f"Bearer {_RACER}")
    assert found is not None and crm_keys.SCOPE_FOUNDER in found.scopes and cache_b
    pg.sql("set session_replication_role = replica; insert into crm_agents (name, owner) "
           "values ('racer', 'o'); set session_replication_role = origin;")
    r = _fail(event_id, _RACER)
    assert r.status_code == 404 and _code(r) == "CONTACT_EVENT_NOT_FOUND", r.text
    assert pg.value("select state from crm_contact_permits "
                    f"where reserved_event_id = {event_id}") == "reserved"


def test_an_agent_key_never_finishes_another_keys_permit(people: dict[str, str], pg: PgCluster,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend layer: an env key holding crm:founder whose name is an
    agent's sends founder_scope false (``resolve`` drops the scope) – another
    key's reservation is 404 for it; the reserving key finishes it."""
    _create("seller")
    assert _create("alpha").status_code == 201
    seller = _issue("seller", scopes=["crm:read", "crm:contact"]).json()["key"]
    event_id = _reserve(seller, people["anna"])
    monkeypatch.setattr(settings, "crm_keys", settings.crm_keys.replace(
        "crm:read|crm:write|crm:contact", "crm:read|crm:write|crm:contact|crm:founder"))
    crm_keys.invalidate_lookups()
    sent: list[dict[str, Any]] = []
    real = db.crm_people_rpc

    async def spy(fn: str, params: dict[str, Any]) -> Any:
        if fn == "crm_finish_contact":
            sent.append(params["p_ctx"])
        return await real(fn, params)

    monkeypatch.setattr(db, "crm_people_rpc", spy)
    r = _fail(event_id, _ALPHA)
    assert r.status_code == 404 and _code(r) == "CONTACT_EVENT_NOT_FOUND", r.text
    assert sent and sent[0]["founder_scope"] is False
    assert pg.value("select state from crm_contact_permits "
                    f"where reserved_event_id = {event_id}") == "reserved"
    r = _fail(event_id, seller)
    assert r.status_code == 200 and r.json()["state"] == "failed", r.text


@pytest.mark.parametrize("status", ["active", "paused", "retired"])
def test_every_agent_create_drops_the_lookup_cache(people: dict[str, str], status: str) -> None:
    """A key named like the new agent loses crm:founder on this process at
    once – every successful create drops the cached lookups, not only a retired one."""
    assert client.get(f"{_BASE}/agents", headers=_h(_READER)).status_code == 200
    assert crm_keys._LOOKUP_CACHE                               # the reader's lookup
    gen = crm_keys._LOOKUP_GEN
    assert _create("seller", status=status).status_code == 201
    assert crm_keys._LOOKUP_GEN > gen and not crm_keys._LOOKUP_CACHE


@pytest.mark.parametrize("write_flag", [True, False])
async def test_missing_lookup_function_with_env_keys_only_is_503(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch,
        write_flag: bool) -> None:
    """Without crm_key_lookup every Bearer key – an env
    key too, the table empty – is 503 CRM_UNAVAILABLE, never the env fallback."""
    monkeypatch.setattr(settings, "crm_write", write_flag)
    assert pg.value("select count(*) from crm_api_keys") == "0"
    pg.sql("alter function crm_key_lookup(text, text) rename to crm_key_lookup_gone")
    try:
        with pytest.raises(crm_keys.AppError) as err:
            await crm_keys.resolve(f"Bearer {_FOUNDER}")
        assert err.value.status_code == 503 and err.value.code == "CRM_UNAVAILABLE"
        r = client.get(f"{_BASE}/agents", headers=_h(_READER))
        assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text
    finally:
        pg.sql("alter function crm_key_lookup_gone(text, text) rename to crm_key_lookup")
