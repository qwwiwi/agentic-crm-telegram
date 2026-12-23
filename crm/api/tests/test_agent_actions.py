"""GET /crm/v1/agents/{name}/actions – the last actions of an agent over people. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_agents, crm_api, crm_contacts, crm_keys, crm_write, db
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
_FOUNDER = "crmkey_test_owner_secret"       # crm:read + crm:founder
_READER = "crmkey_test_reader_secret"       # crm:read only
_NO_READ = "crmkey_test_noread_secret"      # crm:write only
# Every journal kind an agent key writes about a person, but contact_inbound.
_ACTION_KINDS = ("note_added", "status_changed", "tag_added", "tag_removed", "next_action_set",
                 "next_action_done", "promise_added", "promise_resolved", "contact_reserved",
                 "contact_sent", "contact_failed", "contact_confirmed", "temperature_set",
                 "primary_contact_set")
_ITEM_FIELDS = {"event_id", "at", "kind", "label", "person_id", "display_name"}


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _h(key: str = _READER) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _code(r: Any) -> str | None:
    return r.json().get("error", {}).get("code") if r.status_code >= 400 else None


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_contacts", True)
    monkeypatch.setattr(settings, "crm_payment_links", False)
    monkeypatch.setattr(settings, "crm_keys",
                        f"owner-screen:{_sha(_FOUNDER)}:crm:read|crm:founder,"
                        f"reader:{_sha(_READER)}:crm:read,"
                        f"noread:{_sha(_NO_READ)}:crm:write")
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
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield ids


def _create(name: str) -> None:
    r = client.post(f"{_BASE}/agents", headers=_h(_FOUNDER), json={
        "name": name, "owner": "alpha", "host": "app-host", "purpose": "тест"})
    assert r.status_code == 201, r.text


def _event(pg: PgCluster, person: str, kind: str, at: str, *, actor: str = "seller",
           actor_kind: str = "agent", body: str | None = None,
           payload: dict[str, Any] | None = None) -> int:
    """One journal row at ``at``; the trigger stamps the agent of ``actor``."""
    note = "null" if body is None else "'" + body.replace("'", "''") + "'"
    data = json.dumps(payload or {}).replace("'", "''")
    return int(pg.value(
        "with r as (insert into crm_events (person_id, kind, actor, actor_kind, body, "
        f"payload, created_at) values ('{person}', '{kind}', '{actor}', '{actor_kind}', {note}, "
        f"'{data}'::jsonb, '{at}') returning id) select id from r"))


def _actions(name: str, key: str = _READER, **params: Any) -> Any:
    return client.get(f"{_BASE}/agents/{name}/actions", headers=_h(key), params=params)


def test_newest_first_and_the_limit_is_20(people: dict[str, str], pg: PgCluster) -> None:
    _create("seller")
    ids = [_event(pg, people["anna"], "contact_sent", f"2026-11-10T10:{m:02d}:00+00:00")
           for m in range(25)]
    r = _actions("seller")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent"] == "seller" and body["limit"] == 20
    assert [a["event_id"] for a in body["actions"]] == ids[::-1][:20]
    ats = [a["at"] for a in body["actions"]]
    assert ats == sorted(ats, reverse=True)
    assert len(_actions("seller", limit=5).json()["actions"]) == 5
    assert len(_actions("seller", limit=500).json()["actions"]) == 20     # capped, not refused
    assert _actions("seller", limit=0).status_code == 400
    assert _actions("seller", limit="x").status_code == 400
    assert _actions("seller", page=2).status_code == 400                  # no unknown params


def test_equal_timestamps_keep_a_stable_order_by_event_id(people: dict[str, str],
                                                          pg: PgCluster) -> None:
    _create("seller")
    ids = [_event(pg, people["anna"], "note_added", "2026-11-10T10:00:00+00:00", body="x")
           for _ in range(4)]
    first = [a["event_id"] for a in _actions("seller").json()["actions"]]
    assert first == sorted(ids, reverse=True)
    assert [a["event_id"] for a in _actions("seller").json()["actions"]] == first
    assert [a["event_id"] for a in _actions("seller", limit=2).json()["actions"]] == first[:2]


def test_only_this_agents_actions(people: dict[str, str], pg: PgCluster) -> None:
    _create("seller")
    _create("other")
    mine = _event(pg, people["anna"], "contact_sent", "2026-11-10T10:00:00+00:00")
    theirs = _event(pg, people["boris"], "contact_sent", "2026-11-10T11:00:00+00:00",
                    actor="other")
    founder = _event(pg, people["gleb"], "note_added", "2026-11-10T12:00:00+00:00",
                     actor="owner-screen", actor_kind="founder", body="hand note")
    system = _event(pg, people["ira"], "status_changed", "2026-11-10T13:00:00+00:00",
                    actor="seller", actor_kind="system")
    unknown = _event(pg, people["vera"], "contact_sent", "2026-11-10T14:00:00+00:00",
                     actor="a-key-of-nobody")
    got = [a["event_id"] for a in _actions("seller").json()["actions"]]
    assert got == [mine]
    assert [a["event_id"] for a in _actions("other").json()["actions"]] == [theirs]
    assert {founder, system, unknown}.isdisjoint(got)


def test_person_link_name_label_and_a_merged_person(people: dict[str, str],
                                                    pg: PgCluster) -> None:
    _create("seller")
    pg.sql(f"update crm_people set display_name = 'Анна Тестова' where id = '{people['anna']}'")
    _event(pg, people["anna"], "contact_sent", "2026-11-10T10:00:00+00:00")
    _event(pg, people["boris"], "note_added", "2026-11-10T10:01:00+00:00", body="x")
    item = _actions("seller").json()["actions"][1]
    assert item["person_id"] == people["anna"] and item["display_name"] == "Анна Тестова"
    assert item["kind"] == "contact_sent" and item["label"] == "Отправлено сообщение"
    assert set(item) == _ITEM_FIELDS
    # Boris is merged into Anna after the action: the link goes to the root.
    pg.sql(f"update crm_people set merged_into = '{people['anna']}' "
           f"where id = '{people['boris']}'")
    items = _actions("seller").json()["actions"]
    assert items[0]["kind"] == "note_added" and items[0]["label"] == "Добавлена заметка"
    assert items[0]["person_id"] == people["anna"]
    assert items[0]["display_name"] == "Анна Тестова"


def test_excluded_kinds_are_absent(people: dict[str, str], pg: PgCluster) -> None:
    _create("seller")
    kept = [_event(pg, people["anna"], kind, f"2026-11-10T10:{i:02d}:00+00:00",
                   body="x" if kind == "note_added" else None)
            for i, kind in enumerate(_ACTION_KINDS)]
    for i, kind in enumerate(("contact_inbound",)):
        _event(pg, people["anna"], kind, f"2026-11-10T11:{i:02d}:00+00:00")
    got = [a["event_id"] for a in _actions("seller").json()["actions"]]
    assert sorted(got) == sorted(kept)
    assert all(a["label"] for a in _actions("seller").json()["actions"])


def test_payment_link_follows_the_payment_flag(people: dict[str, str], pg: PgCluster,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _create("seller")
    _event(pg, people["anna"], "payment_link_issued", "2026-11-10T10:00:00+00:00",
           payload={"payment_url": "https://pay.example/secret"})
    assert _actions("seller").json()["actions"] == []            # hidden like the timeline
    monkeypatch.setattr(settings, "crm_payment_links", True)
    items = _actions("seller").json()["actions"]
    assert [a["kind"] for a in items] == ["payment_link_issued"]
    assert items[0]["label"] == "Выставлена ссылка на оплату"
    assert "pay.example" not in json.dumps(items)


def test_no_bodies_contacts_urls_or_secrets_in_the_payload(people: dict[str, str],
                                                           pg: PgCluster) -> None:
    _create("seller")
    _event(pg, people["anna"], "note_added", "2026-11-10T10:00:00+00:00",
           body="SECRET-BODY anna@example.com +79000000022",
           payload={"text": "SECRET-TEXT", "tag": "SECRET-TAG", "key_name": "seller",
                    "contact": "anna@example.com"})
    r = _actions("seller")
    assert r.status_code == 200
    for needle in ("SECRET", "anna@example.com", "79000000022", "payload", "actor"):
        assert needle not in r.text, needle
    assert all(set(a) == _ITEM_FIELDS for a in r.json()["actions"])
    assert r.headers["cache-control"].startswith("no-store")


def test_agent_with_no_actions_and_unknown_agent(people: dict[str, str]) -> None:
    _create("seller")
    empty = _actions("seller")
    assert empty.status_code == 200 and empty.json()["actions"] == []
    missing = _actions("nobody")
    assert missing.status_code == 404 and _code(missing) == "AGENT_NOT_FOUND"
    assert _actions("Bad%20Name").status_code == 400


def test_flag_and_auth_like_the_neighbouring_agent_routes(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    _create("seller")
    assert client.get(f"{_BASE}/agents/seller/actions").status_code == 401
    assert _actions("seller", key="nope").status_code == 401
    forbidden = _actions("seller", key=_NO_READ)
    assert forbidden.status_code == 403 and _code(forbidden) == "FORBIDDEN_SCOPE"
    monkeypatch.setattr(settings, "crm_api", False)
    assert _actions("seller").status_code == 404
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", False)        # reads stay, like /agents
    assert _actions("seller").status_code == 200


def test_actions_written_over_http_by_an_agent_key_show_up(people: dict[str, str]) -> None:
    _create("seller")
    issued = client.post(f"{_BASE}/agents/seller/keys", headers=_h(_FOUNDER),
                         json={"scopes": ["crm:read", "crm:write", "crm:contact"]})
    key = issued.json()["key"]
    idem = {"Idempotency-Key": str(uuid.uuid4())}
    note = client.post(f"{_BASE}/persons/{people['anna']}/notes", headers={**_h(key), **idem},
                       json={"body": "позвонить завтра"})
    assert note.status_code == 201, note.text
    # An agent key reads another agent's feed with its own crm:read, as /agents/{name}.
    items = _actions("seller", key=key).json()["actions"]
    assert [(a["kind"], a["person_id"]) for a in items] == [("note_added", people["anna"])]
    assert "позвонить" not in json.dumps(items, ensure_ascii=False)


def test_openapi_documents_the_actions_route(people: dict[str, str]) -> None:
    doc = client.get(f"{_BASE}/openapi.json", headers=_h()).json()
    op = doc["paths"]["/crm/v1/agents/{name}/actions"]["get"]
    assert op["x-required-scope"] == "crm:read"
