"""The accompaniment chat of a person over HTTP. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.

Write: POST /persons/{id}/accompaniment-chat – journal, version, If-Match required,
Idempotency-Key, scopes, flags, 409 / 412, replay, unlink, strict body, no title in the
audit row or the logs. Read: the card field, the list overlay, the lookup by chat, 503 on
a failed read, the key absent with the flag off. Chat ids and titles are synthetic.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_keys, crm_write, db
from app.config import settings
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_write.router)
app.include_router(crm_api.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_WRITER = "crmkey_test_accomp_writer_secret"
_READER = "crmkey_test_accomp_reader_secret"
C1, C2, C3 = -1009000000001, -1009000000002, -1009000000003
TITLE = "Сопровождение тест-синтетика-7"
NEW_RPCS = frozenset({"crm_set_accompaniment_chat", "crm_accompaniment_of",
                      "crm_accompaniment_by_chat"})


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_accompaniment", True)
    monkeypatch.setattr(settings, "crm_keys",
                        f"writer:{_sha(_WRITER)}:crm:read|crm:write,"
                        f"reader:{_sha(_READER)}:crm:read")
    monkeypatch.setattr(settings, "founder_tg_id", fx.FOUNDER)
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", "", raising=False)
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    crm_api._OPENAPI_CACHE.clear()
    crm_keys._LOOKUP_CACHE.clear()


@pytest.fixture
def stub(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[PgRestStub]:
    with PgRestStub(pg) as s:
        monkeypatch.setattr(db.settings, "postgrest_url", s.url)
        yield s


@pytest.fixture
def people(pg: PgCluster, stub: PgRestStub) -> dict[str, str]:
    return fx.seed(pg)


def _h(key: str = _WRITER, idem: str | None = "new", if_match: str | None = None
       ) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}"}
    if idem is not None:
        headers["Idempotency-Key"] = str(uuid.uuid4()) if idem == "new" else idem
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


def _card(pid: str, key: str = _WRITER) -> dict[str, Any]:
    r = client.get(f"{_BASE}/persons/{pid}", headers=_h(key, idem=None))
    assert r.status_code == 200, r.text
    return dict(r.json())


def _version(pid: str) -> int:
    return int(_card(pid)["crm_version"])


def _post(pid: str, body: Any, *, key: str = _WRITER, idem: str | None = "new",
          if_match: str | None = "auto") -> Any:
    match = f'"{_version(pid)}"' if if_match == "auto" else if_match
    return client.post(f"{_BASE}/persons/{pid}/accompaniment-chat",
                       content=json.dumps(body).encode(),
                       headers={**_h(key, idem, match), "Content-Type": "application/json"})


def _link(pid: str, chat: int, role: str = "owner", **extra: Any) -> dict[str, Any]:
    r = _post(pid, {"chat_id": chat, "role": role, **extra})
    assert r.status_code == 200, r.text
    return dict(r.json())


def _code(r: Any) -> str:
    return str(r.json()["error"]["code"])


def _q(pg: PgCluster, sql: str) -> Any:
    out = pg.value(sql)
    return json.loads(out) if out[:1] in ("{", "[") else out


def _audit(pg: PgCluster) -> list[dict[str, Any]]:
    return list(_q(pg, "select coalesce(json_agg(a order by id), '[]') from crm_audit a"))


def _new_rpc_calls(stub: PgRestStub) -> list[str]:
    return [c.table for c in stub.calls if c.table in NEW_RPCS]


# ── B. the write route ───────────────────────────────────────────────────────

def test_write_journals_and_bumps_the_version(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    before = _version(pid)
    r = _post(pid, {"chat_id": C1, "role": "owner", "title": f"  {TITLE}  "})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["person_id"] == pid
    assert body["accompaniment_chat"] == {"chat_id": C1, "status": "active", "role": "owner"}
    assert body["changed"] is True and body["previous_chat_id"] is None
    assert body["version"] == before + 1 == _version(pid)
    events = _q(pg, "select coalesce(json_agg(e order by id), '[]') from crm_events e "
                    f"where person_id = '{pid}' and kind = 'accompaniment_chat_set'")
    assert len(events) == 1 and events[0]["id"] == body["event_id"]
    assert events[0]["payload"]["chat_id"] == C1
    assert TITLE not in json.dumps(events, ensure_ascii=False)
    # The title is stored cleaned, only in the link table.
    assert pg.value("select title from crm_accompaniment_chats") == TITLE
    rows = _audit(pg)
    assert [(a["key_name"], a["method"], a["route"], a["person_id"], a["status"],
             a["error_code"]) for a in rows] == [
        ("writer", "POST", "/crm/v1/persons/{person_id}/accompaniment-chat", pid, 200, None)]


def test_write_without_if_match_is_400(people: dict[str, str], pg: PgCluster) -> None:
    for headers in ({"if_match": None}, {"if_match": ""}):
        r = _post(people["anna"], {"chat_id": C1, "role": "owner"}, **headers)
        assert r.status_code == 400, r.text
        assert _code(r) == "VALIDATION_ERROR"
        assert ["header", "If-Match"] in [e["loc"] for e in r.json()["error"]["details"]]
    assert pg.value("select count(*) from crm_accompaniment_chats") == "0"
    assert {a["status"] for a in _audit(pg)} == {400}


def test_write_without_idempotency_key_is_400(people: dict[str, str], pg: PgCluster) -> None:
    r = _post(people["anna"], {"chat_id": C1, "role": "owner"}, idem=None)
    assert r.status_code == 400 and _code(r) == "IDEMPOTENCY_KEY_REQUIRED"
    assert pg.value("select count(*) from crm_accompaniment_chats") == "0"


def test_write_with_a_read_only_key_is_403(people: dict[str, str], pg: PgCluster) -> None:
    r = _post(people["anna"], {"chat_id": C1, "role": "owner"}, key=_READER, if_match='"0"')
    assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE"
    assert pg.value("select count(*) from crm_accompaniment_chats") == "0"


def test_write_second_owner_is_409_with_the_owner(people: dict[str, str]) -> None:
    _link(people["anna"], C1)
    r = _post(people["boris"], {"chat_id": C1, "role": "owner"})
    assert r.status_code == 409 and _code(r) == "ACCOMPANIMENT_CHAT_HAS_OWNER"
    assert r.json()["error"]["details"]["owner_person_id"] == people["anna"]
    # A member of the same chat is fine.
    assert _link(people["boris"], C1, "member")["accompaniment_chat"]["role"] == "member"


def test_write_stale_version_is_412_with_the_version(people: dict[str, str]) -> None:
    pid = people["anna"]
    _link(pid, C1)
    current = _version(pid)
    r = _post(pid, {"chat_id": C2, "role": "owner"}, if_match=f'"{current - 1}"')
    assert r.status_code == 412 and _code(r) == "VERSION_MISMATCH"
    assert r.json()["error"]["details"]["version"] == current


def test_write_replay_with_the_same_key(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    key = str(uuid.uuid4())
    match = f'"{_version(pid)}"'
    first = _post(pid, {"chat_id": C1, "role": "owner", "title": TITLE}, idem=key, if_match=match)
    again = _post(pid, {"chat_id": C1, "role": "owner", "title": TITLE}, idem=key, if_match=match)
    assert first.status_code == again.status_code == 200
    assert again.headers.get("idempotent-replayed") == "true"
    assert again.json() == first.json()
    assert pg.value("select count(*) from crm_accompaniment_chats") == "1"
    other = _post(pid, {"chat_id": C2, "role": "owner"}, idem=key, if_match=match)
    assert other.status_code == 422 and _code(other) == "IDEMPOTENCY_KEY_REUSED"
    # The stored answer carries no title.
    stored = pg.value("select string_agg(response::text, ' ') from crm_idempotency")
    assert TITLE not in stored


def test_write_unlink_with_null_chat(people: dict[str, str], pg: PgCluster) -> None:
    pid = people["anna"]
    _link(pid, C1)
    r = _post(pid, {"chat_id": None})
    assert r.status_code == 200, r.text
    assert r.json()["changed"] is True and r.json()["previous_chat_id"] == C1
    assert r.json()["accompaniment_chat"]["status"] == "removed"
    assert pg.value("select status from crm_accompaniment_chats") == "removed"
    # Nothing to remove any more: a clean no-op.
    again = _post(pid, {"chat_id": None})
    assert again.status_code == 200 and again.json()["changed"] is False


@pytest.mark.parametrize("body", [
    {"chat_id": None, "role": "owner"},          # role with a null chat
    {"chat_id": None, "title": "x"},             # title with a null chat
    {"chat_id": C1},                             # role missing
    {"chat_id": C1, "role": "admin"},
    {"chat_id": float(C1), "role": "owner"},     # a JSON float
    {"chat_id": str(C1), "role": "owner"},       # a JSON string
    {"chat_id": True, "role": "owner"},          # a JSON bool
    {"chat_id": -123456789, "role": "owner"},    # a small group
    {"chat_id": 1009000000001, "role": "owner"},
    {"chat_id": -10 ** 19, "role": "owner"},     # beyond bigint
    {"chat_id": C1, "role": "owner", "title": "я" * 201},
    {"chat_id": C1, "role": "owner", "title": 5},
    {"chat_id": C1, "role": "owner", "extra": 1},
    {"role": "owner"},                           # chat_id missing
])
def test_write_bad_body_is_400(people: dict[str, str], pg: PgCluster, body: Any) -> None:
    r = _post(people["anna"], body)
    assert r.status_code == 400, (body, r.text)
    assert _code(r) == "VALIDATION_ERROR"
    assert "я" * 50 not in r.text
    assert pg.value("select count(*) from crm_accompaniment_chats") == "0"


def test_write_title_cleaned_to_200_is_accepted(people: dict[str, str], pg: PgCluster) -> None:
    title = " ".join(["я" * 99, "я" * 100]) + "   \n "
    _link(people["anna"], C1, title=title)
    assert pg.value("select char_length(title) from crm_accompaniment_chats") == "200"


def test_write_sql_22023_is_400_not_500(people: dict[str, str], pg: PgCluster,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    real = db.crm_people_rpc

    async def fake(name: str, body: dict[str, Any], **kw: Any) -> Any:
        if name == "crm_set_accompaniment_chat":
            raise db.DatabaseRequestError("rpc failed", status=400, code="22023")
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", fake)
    r = _post(people["anna"], {"chat_id": C1, "role": "owner"})
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text


def test_write_db_down_is_503(people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    real = db.crm_people_rpc

    async def fake(name: str, body: dict[str, Any], **kw: Any) -> Any:
        if name == "crm_set_accompaniment_chat":
            raise db.DatabaseRequestError("rpc failed", status=503, code=None)
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", fake)
    r = _post(people["anna"], {"chat_id": C1, "role": "owner"})
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text


def test_write_unknown_person_is_404(people: dict[str, str]) -> None:
    r = _post(str(uuid.uuid4()), {"chat_id": C1, "role": "owner"}, if_match='"0"')
    assert r.status_code == 404 and _code(r) == "PERSON_NOT_FOUND"


def test_write_title_never_in_audit_or_logs(people: dict[str, str], pg: PgCluster,
                                            caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    pid = people["anna"]
    _link(pid, C1, title=TITLE)
    _post(people["boris"], {"chat_id": C1, "role": "owner", "title": TITLE})   # 409
    _post(pid, {"chat_id": C1, "role": "owner", "title": TITLE + "я" * 300})  # 400
    _card(pid)
    client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None))
    client.get(f"{_BASE}/persons", headers=_h(idem=None))
    assert caplog.records, "nothing was logged: the capture is not working"
    assert TITLE not in caplog.text
    assert TITLE not in json.dumps(_audit(pg), ensure_ascii=False)
    assert {a["status"] for a in _audit(pg)} == {200, 409, 400}


def test_write_flag_off_is_404_and_touches_no_new_function(
        people: dict[str, str], pg: PgCluster, stub: PgRestStub,
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_accompaniment", False)
    pid = people["anna"]
    r = _post(pid, {"chat_id": C1, "role": "owner"}, if_match='"0"')
    assert r.status_code == 404 and _code(r) == "NOT_FOUND"
    assert r.headers["cache-control"] == "no-store"
    assert pg.value("select count(*) from crm_audit") == "0"
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None))
    assert r.status_code == 404 and _code(r) == "NOT_FOUND"
    card = _card(pid)
    assert "accompaniment_chat" not in card
    items = client.get(f"{_BASE}/persons", headers=_h(idem=None)).json()["items"]
    assert items and all("accompaniment_chat" not in i for i in items)
    assert _new_rpc_calls(stub) == []
    doc = crm_api.crm_openapi()
    assert "/crm/v1/accompaniment-chats/{chat_id}" not in doc["paths"]
    assert "/crm/v1/persons/{person_id}/accompaniment-chat" not in doc["paths"]


# ── C. the reads ─────────────────────────────────────────────────────────────

def test_read_card_shows_active_removed_conflict_and_null(people: dict[str, str],
                                                         pg: PgCluster) -> None:
    anna, boris, vera = people["anna"], people["boris"], people["vera"]
    assert _card(people["gleb"])["accompaniment_chat"] is None
    _link(anna, C1, title=TITLE)
    assert _card(anna)["accompaniment_chat"] == {
        "chat_id": C1, "title": TITLE, "status": "active", "role": "owner", "chat_ids": None}
    _link(vera, C3, "member")
    assert _post(vera, {"chat_id": None}).status_code == 200
    assert _card(vera)["accompaniment_chat"] == {
        "chat_id": C3, "title": None, "status": "removed", "role": "member", "chat_ids": None}
    _link(boris, C2)
    out = json.loads(pg.value(f"select crm_person_merge('{anna}', '{boris}', 'test', "
                              "'same person')::text"))
    assert pg.value(f"select crm_person_root('{boris}')") == anna, out
    chat = _card(anna)["accompaniment_chat"]
    assert chat["status"] == "conflict"
    assert chat["chat_id"] is None and chat["role"] is None and chat["title"] is None
    assert sorted(chat["chat_ids"]) == sorted([C1, C2])


def test_read_card_failing_accompaniment_read_is_503(people: dict[str, str],
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    real = db.crm_people_rpc

    async def fake(name: str, body: dict[str, Any], **kw: Any) -> Any:
        if name == "crm_accompaniment_of":
            # As PostgREST answers before its table exists (PGRST202).
            raise db.DatabaseRequestError("rpc failed", status=404, code="PGRST202")
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", fake)
    r = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text
    r = client.get(f"{_BASE}/persons", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text


def test_read_list_shows_the_field_with_one_rpc_a_page(people: dict[str, str],
                                                       stub: PgRestStub) -> None:
    _link(people["anna"], C1, title=TITLE)
    _link(people["boris"], C1, "member")
    stub.calls.clear()
    r = client.get(f"{_BASE}/persons?limit=100", headers=_h(idem=None))
    assert r.status_code == 200, r.text
    items = {i["person_id"]: i for i in r.json()["items"]}
    assert len(items) >= 3
    assert items[people["anna"]]["accompaniment_chat"]["chat_id"] == C1
    assert items[people["anna"]]["accompaniment_chat"]["role"] == "owner"
    assert items[people["boris"]]["accompaniment_chat"]["role"] == "member"
    others = [i for p, i in items.items() if p not in (people["anna"], people["boris"])]
    assert others and all(i["accompaniment_chat"] is None for i in others)
    assert _new_rpc_calls(stub) == ["crm_accompaniment_of"]
    # Two pages: one call each, only the page's ids.
    stub.calls.clear()
    page = client.get(f"{_BASE}/persons?limit=2", headers=_h(idem=None)).json()
    assert len(page["items"]) == 2
    calls = [c for c in stub.calls if c.table in NEW_RPCS]
    assert [c.table for c in calls] == ["crm_accompaniment_of"]


def test_read_list_sees_a_relink_at_once(people: dict[str, str]) -> None:
    _link(people["anna"], C1)
    first = client.get(f"{_BASE}/persons?limit=100", headers=_h(idem=None)).json()
    _link(people["anna"], C2)
    second = client.get(f"{_BASE}/persons?limit=100", headers=_h(idem=None)).json()
    # The same snapshot (it is cached), a live overlay.
    assert first["snapshot_at"] == second["snapshot_at"]
    chat = {i["person_id"]: i["accompaniment_chat"] for i in second["items"]}
    assert chat[people["anna"]]["chat_id"] == C2


def test_read_lookup_returns_owner_and_members(people: dict[str, str]) -> None:
    _link(people["anna"], C1, title=TITLE)
    _link(people["boris"], C1, "member")
    _link(people["gleb"], C1, "member")
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(_READER, idem=None))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["chat_id"] == C1 and body["title"] == TITLE and body["status"] == "active"
    assert body["owner"]["person_id"] == people["anna"] and body["owner"]["linked_at"]
    assert {m["person_id"] for m in body["members"]} == {people["boris"], people["gleb"]}


def test_read_lookup_members_only_has_null_owner(people: dict[str, str]) -> None:
    _link(people["boris"], C2, "member")
    body = client.get(f"{_BASE}/accompaniment-chats/{C2}", headers=_h(idem=None)).json()
    assert body["owner"] is None
    assert [m["person_id"] for m in body["members"]] == [people["boris"]]


def test_read_lookup_root_ids_after_a_merge(people: dict[str, str], pg: PgCluster) -> None:
    _link(people["gleb"], C1)
    pg.value(f"select crm_person_merge('{people['anna']}', '{people['gleb']}', 'test', "
             "'same person')::text")
    body = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None)).json()
    assert body["owner"]["person_id"] == people["anna"]


def test_read_lookup_never_linked_is_404_and_bad_id_is_400(people: dict[str, str]) -> None:
    r = client.get(f"{_BASE}/accompaniment-chats/{C3}", headers=_h(idem=None))
    assert r.status_code == 404 and _code(r) == "ACCOMPANIMENT_CHAT_NOT_FOUND"
    for bad in ("-123456789", "1009000000001", "abc", "-1009000000001.0",
                "-99999999999999999999"):
        r = client.get(f"{_BASE}/accompaniment-chats/{bad}", headers=_h(idem=None))
        assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", (bad, r.text)


def test_read_lookup_needs_a_key(people: dict[str, str]) -> None:
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}")
    assert r.status_code == 401


def test_read_openapi_lists_both_operations_with_scopes() -> None:
    doc = crm_api.crm_openapi()
    get = doc["paths"]["/crm/v1/accompaniment-chats/{chat_id}"]["get"]
    assert get["x-required-scope"] == "crm:read"
    post = doc["paths"]["/crm/v1/persons/{person_id}/accompaniment-chat"]["post"]
    assert post["x-required-scope"] == "crm:write"
    params = {p["name"]: p for p in post["parameters"]}
    assert params["If-Match"]["required"] is True
    assert params["Idempotency-Key"]["required"] is True
    ref = post["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    schema = doc["components"]["schemas"][ref.rsplit("/", 1)[1]]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {"chat_id", "role", "title"}
    assert "accompaniment_chat" in doc["components"]["schemas"]["PersonCard"]["properties"]
    assert "accompaniment_chat" in doc["components"]["schemas"]["PersonListItem"]["properties"]


# ── strict RPC shapes, no hidden dependency ───────────────

def _fake_rpc(monkeypatch: pytest.MonkeyPatch, name: str, answer: Any,
              seen: list[dict[str, Any]] | None = None) -> None:
    """``db.crm_people_rpc`` with ``name`` answering ``answer`` (a callable gets
    the person ids / the body; an exception instance is raised); ``seen`` records
    the bodies of ``name``'s calls."""
    real = db.crm_people_rpc

    async def fake(rpc: str, body: dict[str, Any], **kw: Any) -> Any:
        if rpc != name:
            return await real(rpc, body, **kw)
        if seen is not None:
            seen.append(body)
        if isinstance(answer, BaseException):
            raise answer
        return answer(body) if callable(answer) else answer

    monkeypatch.setattr(db, "crm_people_rpc", fake)


@pytest.mark.parametrize("chat", [
    {"status": "active"},                                        # no chat_id, no role
    {"status": "active", "chat_id": C1},                         # no role
    {"status": "active", "role": "owner"},                       # no chat_id
    {"status": "active", "chat_id": str(C1), "role": "owner"},   # chat_id a string
    {"status": "active", "chat_id": True, "role": "owner"},      # chat_id a bool
    {"status": "active", "chat_id": C1, "role": "owner", "chat_ids": [C1, C2]},
    {"status": "removed", "chat_id": C1},                        # no role
    {"status": "removed", "role": "member"},                     # no chat_id
    {"status": "conflict"},                                      # no chat_ids
    {"status": "conflict", "chat_ids": []},
    {"status": "conflict", "chat_ids": [C1, C2], "chat_id": C1},
    {"status": "conflict", "chat_ids": [C1, C2], "role": "owner"},
])
def test_read_incomplete_chat_is_503_never_a_null_field(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch, chat: dict[str, Any]) -> None:
    pid = people["anna"]
    _fake_rpc(monkeypatch, "crm_accompaniment_of",
              lambda body: {p: chat for p in body["p_people"]})
    r = client.get(f"{_BASE}/persons/{pid}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", (chat, r.text)
    r = client.get(f"{_BASE}/persons", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", (chat, r.text)


@pytest.mark.parametrize("chat", [
    {"status": "active", "chat_id": C1, "title": None, "role": "member"},
    {"status": "removed", "chat_id": C1, "title": TITLE, "role": "owner"},
    {"status": "conflict", "chat_id": None, "title": None, "role": None,
     "chat_ids": [C1, C2]},
])
def test_read_complete_chat_shapes_pass(people: dict[str, str], monkeypatch: pytest.MonkeyPatch,
                                        chat: dict[str, Any]) -> None:
    pid = people["anna"]
    _fake_rpc(monkeypatch, "crm_accompaniment_of",
              lambda body: {p: chat for p in body["p_people"]})
    assert _card(pid)["accompaniment_chat"] == {"chat_ids": None, **chat}


@pytest.mark.parametrize("answer", [
    {},                            # the id left out
    None,                          # no object at all
    "weird-status",                # {pid: {"status": "weird"}}
])
def test_read_accompaniment_of_guards_are_503(people: dict[str, str],
                                              monkeypatch: pytest.MonkeyPatch,
                                              answer: Any) -> None:
    def reply(body: dict[str, Any]) -> Any:
        if answer == "weird-status":
            return {p: {"status": "weird"} for p in body["p_people"]}
        return answer

    _fake_rpc(monkeypatch, "crm_accompaniment_of", reply)
    r = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text
    r = client.get(f"{_BASE}/persons", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", r.text


@pytest.mark.parametrize("answer", [
    {"title": None, "status": "active", "owner": None, "members": []},        # no chat_id
    {"chat_id": C1, "title": None, "owner": None, "members": []},             # no status
    {"chat_id": C1, "title": None, "status": "active", "members": []},        # no owner
    {"chat_id": C1, "title": None, "status": "active", "owner": None},        # no members
    {"chat_id": str(C1), "status": "active", "owner": None, "members": []},
    {"chat_id": C1, "status": "active", "owner": "x", "members": []},
    {"chat_id": C1, "status": "active", "owner": None, "members": None},
])
def test_read_lookup_incomplete_answer_is_503(people: dict[str, str],
                                              monkeypatch: pytest.MonkeyPatch,
                                              answer: dict[str, Any]) -> None:
    _fake_rpc(monkeypatch, "crm_accompaniment_by_chat", answer)
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE", (answer, r.text)


def test_read_lookup_complete_answer_without_title_passes(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_rpc(monkeypatch, "crm_accompaniment_by_chat",
              {"chat_id": C1, "status": "removed", "owner": None, "members": []})
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None))
    assert r.status_code == 200, r.text
    assert r.json() == {"chat_id": C1, "title": None, "status": "removed", "owner": None,
                        "members": []}


def test_read_lookup_sql_22023_is_400(people: dict[str, str],
                                      monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_rpc(monkeypatch, "crm_accompaniment_by_chat",
              db.DatabaseRequestError("rpc failed", status=400, code="22023"))
    r = client.get(f"{_BASE}/accompaniment-chats/{C1}", headers=_h(idem=None))
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text


@pytest.mark.parametrize("if_match", ["abc", "*", '"0", "0"', '"0', '0"'])
def test_write_unparsable_if_match_is_400_with_the_header(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch,
        if_match: str) -> None:
    seen: list[dict[str, Any]] = []
    _fake_rpc(monkeypatch, "crm_set_accompaniment_chat", {"http": 200, "body": {}}, seen)
    r = _post(people["anna"], {"chat_id": C1, "role": "owner"}, if_match=if_match)
    assert r.status_code == 400, r.text
    assert _code(r) == "VALIDATION_ERROR"
    assert ["header", "If-Match"] in [e["loc"] for e in r.json()["error"]["details"]]
    assert seen == []


def test_write_missing_role_names_the_field_and_calls_no_rpc(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    _fake_rpc(monkeypatch, "crm_set_accompaniment_chat", {"http": 200, "body": {}}, seen)
    r = _post(people["anna"], {"chat_id": C1})
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert ["body", "role"] in [e["loc"] for e in r.json()["error"]["details"]]
    assert seen == []


def test_read_list_one_rpc_a_page_with_the_page_ids(people: dict[str, str],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    real = db.crm_people_rpc

    async def spy(rpc: str, body: dict[str, Any], **kw: Any) -> Any:
        if rpc == "crm_accompaniment_of":
            seen.append(body)
        return await real(rpc, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", spy)
    first = client.get(f"{_BASE}/persons?limit=2", headers=_h(idem=None))
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["items"]) == 2 and page["next_cursor"]
    assert [b["p_people"] for b in seen] == [[i["person_id"] for i in page["items"]]]
    seen.clear()
    second = client.get(f"{_BASE}/persons?limit=2&cursor={page['next_cursor']}",
                        headers=_h(idem=None))
    assert second.status_code == 200, second.text
    nxt = second.json()["items"]
    assert nxt and not {i["person_id"] for i in nxt} & {i["person_id"] for i in page["items"]}
    assert [b["p_people"] for b in seen] == [[i["person_id"] for i in nxt]]


# A route that does not return the card never reads the accompaniment chat.

def _failing_accompaniment(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    _fake_rpc(monkeypatch, "crm_accompaniment_of",
              db.DatabaseRequestError("rpc failed", status=404, code="PGRST202"), seen)
    return seen


def test_status_route_does_not_read_the_accompaniment_chat(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _failing_accompaniment(monkeypatch)
    r = client.post(f"{_BASE}/persons/{people['anna']}/status",
                    json={"status": "postponed", "reason": "not_now", "until": (date.today() + timedelta(days=30)).isoformat()},
                    headers=_h())
    assert r.status_code == 200, r.text
    assert "accompaniment_chat" not in r.json()
    assert seen == []
    # The card still depends on it: fail-closed.
    r = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE"
    assert len(seen) == 1


def test_primary_contact_route_does_not_read_the_accompaniment_chat(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _failing_accompaniment(monkeypatch)
    r = client.post(f"{_BASE}/persons/{people['anna']}/primary-contact",
                    json={"kind": "tg", "tg_id": fx.TG_ANNA}, headers=_h())
    assert r.status_code == 200, r.text
    assert "accompaniment_chat" not in r.json()
    assert seen == []


async def test_build_card_reads_by_default_and_skips_on_request(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _failing_accompaniment(monkeypatch)
    card = await crm_api.build_card(people["anna"], accompaniment=False)
    assert "accompaniment_chat" not in card.model_fields_set and seen == []
    with pytest.raises(Exception) as err:
        await crm_api.build_card(people["anna"])
    assert getattr(err.value, "status_code", None) == 503 and len(seen) == 1
