"""POST /crm/v1/persons:from-dm – the card of a person who only wrote in the DM – on a real database."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_contacts, crm_dm_archive, crm_forms, crm_keys, crm_write, db
from app import crm_people_linker as linker
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import SCHEMA, PgCluster, PgRestStub, Server

_KEY, _READER = "crmkey_test_from_dm", "crmkey_test_from_dm_reader"
_INTAKE = "crmkey_test_from_dm_intake"
_PATH = "/crm/v1/persons:from-dm"
TG = 9000000601


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture
def pg(server: Server) -> Iterator[PgCluster]:
    """A database of its own for every test: they count people."""
    cluster = server.database()
    yield cluster
    cluster.close()


@pytest.fixture
def client(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The routes around the card; the owner and one team account are set."""
    monkeypatch.setattr(settings, "crm_keys",
                        f"sales-agent:{_sha(_KEY)}:crm:read|crm:write|crm:contact|agent:dm-archive:write,"
                        f"screen:{_sha(_READER)}:crm:read,"
                        f"intake:{_sha(_INTAKE)}:crm:write|agent:dm-archive:write|agent:dm-events:write")
    monkeypatch.setattr(settings, "founder_tg_id", 900000001)
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", "900000002")
    crm_keys._LOOKUP_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    app = FastAPI()
    register_error_handlers(app)
    for module in (crm_forms, crm_dm_archive, crm_write, crm_contacts, crm_api):
        app.include_router(module.router)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield TestClient(app)


def _message(tg: int = TG, **over: Any) -> dict[str, Any]:
    sent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return {"chat_tg_id": tg, "msg_id": 7, "sent_at": sent, "display_name": "Ольга Выдуманная", **over}


def _post(client: TestClient, path: str, body: dict[str, Any], *, key: str = _KEY,
          idem: str | None = None) -> Any:
    return client.post(path, json=body, headers={"Authorization": f"Bearer {key}",
                                                 "Idempotency-Key": idem or str(uuid.uuid4())})


def _card(client: TestClient, person: str) -> dict[str, Any]:
    return client.get(f"/crm/v1/persons/{person}", headers={"Authorization": f"Bearer {_KEY}"}).json()


def _count(pg: PgCluster, what: str) -> int:
    return int(pg.sql(f"select count(*) from {what}").stdout)


def test_a_new_person_gets_a_card_and_a_repeat_finds_it(client: TestClient, pg: PgCluster) -> None:
    made = _post(client, _PATH, _message())
    assert made.status_code == 201, made.text
    person = made.json()["person_id"]
    assert made.json() == {"person_id": person, "created": True, "warnings": []}

    card = _card(client, person)
    assert card["display_name"] == "Ольга Выдуманная"
    assert [(t["tg_id"], t["owned"]) for t in card["identity"]["telegram"]] == [(TG, True)]
    assert [(t["kind"], t["source"]) for t in card["acq_touches"]] == [("dm_contact", "dm")]
    found = _post(client, "/crm/v1/persons:lookup", {"tg_id": TG}).json()["matches"]
    assert [m["person_id"] for m in found] == [person]

    again = _post(client, _PATH, _message(msg_id=8, display_name="Другое имя"))
    assert (again.status_code, again.json()) == (200, {"person_id": person, "created": False, "warnings": []})
    # The linker reads the same row on its own pass: still one person.
    asyncio.run(linker.run_pass(full=True))
    assert _count(pg, "crm_people") == 1
    assert _count(pg, "crm_events where kind = 'person_added'") == 1


def test_the_same_request_is_answered_from_the_store(client: TestClient) -> None:
    body, idem = _message(), str(uuid.uuid4())
    first, second = (_post(client, _PATH, body, idem=idem) for _ in range(2))
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.headers["Idempotent-Replayed"] == "true"
    assert first.json() == second.json()


def test_two_agents_at_once_open_one_card(client: TestClient, pg: PgCluster) -> None:
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda n: _post(client, _PATH, _message(msg_id=n)), range(1, 5)))
    assert sorted(a.status_code for a in answers) == [200, 200, 200, 201]
    assert len({a.json()["person_id"] for a in answers}) == 1
    assert _count(pg, "crm_people") == 1


@pytest.mark.parametrize("tg", [900000001, 900000002])
def test_the_owner_and_the_team_get_no_card(client: TestClient, pg: PgCluster, tg: int) -> None:
    refused = _post(client, _PATH, _message(tg))
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "TEAM_ACCOUNT")
    assert _count(pg, "crm_people") == 0


@pytest.mark.parametrize("over", [
    {"chat_tg_id": -1009000000004}, {"chat_tg_id": "9000000601"}, {"msg_id": 0}, {"msg_id": None},
    {"sent_at": "2025-12-31T00:00:00+00:00"}, {"sent_at": "2126-01-01T00:00:00+00:00"},
    {"sent_at": "2026-12-31T10:00:00"}, {"text": "лишнее поле"},
])
def test_a_wrong_message_is_refused(client: TestClient, pg: PgCluster, over: dict[str, Any]) -> None:
    refused = _post(client, _PATH, _message(**over))
    assert (refused.status_code, refused.json()["error"]["code"]) == (400, "VALIDATION_ERROR"), refused.text
    assert _count(pg, "crm_people") == 0


@pytest.mark.parametrize("key", [_READER, _INTAKE])
def test_it_needs_both_the_right_to_read_and_to_write(client: TestClient, pg: PgCluster, key: str) -> None:
    """The answer says who is in the CRM: a key of a form or a bot (crm:write only) must not ask."""
    known = _post(client, _PATH, _message()).json()["person_id"]
    for body in (_message(), _message(TG + 1)):
        refused = _post(client, _PATH, body, key=key)
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "FORBIDDEN_SCOPE")
        assert known not in refused.text
    assert _count(pg, "crm_people") == 1


def test_the_document_names_both_rights(client: TestClient) -> None:
    document = client.get("/crm/v1/openapi.json", headers={"Authorization": f"Bearer {_KEY}"}).json()
    operation = document["paths"][_PATH]["post"]
    assert operation["security"] == [{"bearer": ["crm:read", "crm:write"]}]
    assert operation["x-required-scope"] == "crm:read crm:write"


def test_a_known_person_is_answered_and_nothing_is_written(client: TestClient, pg: PgCluster) -> None:
    touch = {"kind": "bot_start", "source_ref": "start-601", "source": "reels", "tg_id": TG,
             "name": "Ольга", "occurred_at": _message()["sent_at"]}
    assert _post(client, "/crm/ingest/touches", touch).status_code == 200
    asyncio.run(linker.run_pass(full=True))
    known = _post(client, _PATH, _message())
    assert (known.status_code, known.json()["created"]) == (200, False)
    assert [t["kind"] for t in _card(client, known.json()["person_id"])["acq_touches"]] == ["bot_start"]
    assert _count(pg, "crm_events where kind = 'person_added'") == 0


def test_the_same_name_is_a_warning(client: TestClient) -> None:
    first = _post(client, _PATH, _message()).json()["person_id"]
    crm_api._SNAPSHOT_CACHE.clear()  # the list behind the hint is up to 30 s old
    second = _post(client, _PATH, _message(TG + 1, display_name="ольга  выдуманная"))
    assert second.status_code == 201
    assert second.json()["warnings"] == [{"code": "POSSIBLE_DUPLICATE", "person_ids": [first]}]


def test_two_cards_with_one_id_are_for_a_human(client: TestClient, pg: PgCluster) -> None:
    """The id belongs to one person, and a row with it was pinned to another by hand."""
    owner = _post(client, _PATH, _message()).json()["person_id"]
    other = _post(client, _PATH, _message(TG + 1, display_name="Пётр")).json()["person_id"]
    pg.sql("insert into crm_bot_users (tg_id, source) values "
           f"({TG}, 'reels')")
    asyncio.run(linker.run_pass(full=True))
    pg.sql(f"update crm_person_links set person_id = '{other}', pinned = true "
           f"where source_table = 'crm_bot_users' and source_id = '{TG}'")
    refused = _post(client, _PATH, _message())
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "PERSON_CONFLICT")
    assert refused.json()["error"]["details"]["person_ids"] == sorted([owner, other])


def test_the_linker_switched_off_opens_nothing(client: TestClient, pg: PgCluster) -> None:
    pg.sql("update crm_linker_config set enabled = false")
    refused = _post(client, _PATH, _message())
    assert (refused.status_code, refused.json()["error"]["code"]) == (503, "CRM_UNAVAILABLE")
    assert _count(pg, "crm_people") == 0


def test_the_card_is_no_permit_and_the_archive_takes_the_chat(client: TestClient) -> None:
    person = _post(client, _PATH, _message()).json()["person_id"]
    permit = {"channel": "founder_dm", "purpose": "reply", "text_sha256": "a" * 64}
    refused = _post(client, f"/crm/v1/persons/{person}/contact-events", permit)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "INBOUND_UNKNOWN")

    now = datetime.now(timezone.utc).isoformat()
    batch = {"items": [{"chat_tg_id": TG, "msg_id": 7, "author": "lead", "text": "Добрый день", "sent_at": now}],
             "chat_status": [{"tg_id": TG, "status": "covered", "covered_through": now}]}
    assert _post(client, "/crm/ingest/dm-messages", batch).json()["unknown"] == 0
    allowed = _post(client, f"/crm/v1/persons/{person}/contact-events", permit)
    assert allowed.status_code == 201, allowed.text


def test_a_typed_id_is_not_proved_by_the_agent(client: TestClient, pg: PgCluster) -> None:
    """A form with a Telegram id typed by hand does not join a card opened on the agent's word."""
    person = _post(client, _PATH, _message()).json()["person_id"]
    form = {"kind": "form_signup", "source_ref": "form-1", "source": "landing", "tg_id": TG,
            "email": "typed@demo.example", "occurred_at": datetime.now(timezone.utc).isoformat()}
    assert _post(client, "/crm/ingest/touches", form).status_code == 200
    asyncio.run(linker.run_pass(full=True))
    assert [t["kind"] for t in _card(client, person)["acq_touches"]] == ["dm_contact"]


def test_intake_cannot_send_this_touch(client: TestClient) -> None:
    touch = {"kind": "dm_contact", "source_ref": "x", "source": "dm", "tg_id": TG,
             "occurred_at": _message()["sent_at"]}
    assert _post(client, "/crm/ingest/touches", touch).status_code in (400, 422)


def test_the_update_can_be_applied_twice(client: TestClient, pg: PgCluster) -> None:
    """install.sh applies this file to an installed database too, every time it runs."""
    person = _post(client, _PATH, _message()).json()["person_id"]
    pg.sql((SCHEMA / "09_from_dm.sql").read_text(encoding="utf-8"))
    assert _post(client, _PATH, _message()).json()["person_id"] == person
