"""The intake ``/crm/ingest/*``: how a stranger becomes a person the agent sees.

The same steps as «Как человек попадает в CRM» of crm/README.md, over the real routes and
SQL; the linker pass that the server runs every two minutes is called directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_contacts, crm_dm_archive, crm_forms, crm_intake, crm_keys, db
from app import crm_people_linker as linker
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import PgCluster, PgRestStub

_AGENT, _INTAKE = "crmkey_test_agent", "crmkey_test_intake"
_FORM = {"name": "Анна Пример", "email": "anna@example.com", "telegram": "@anna_example",
         "role": "владелец", "business": "студия", "task": "отвечать на заявки быстрее",
         "experience": "нет", "consent": True}


def _entry(name: str, key: str, scopes: str) -> str:
    return f"{name}:{hashlib.sha256(key.encode()).hexdigest()}:{scopes}"


@pytest.fixture
def client(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The intake and the read routes with the two keys README tells to issue."""
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    monkeypatch.setattr(settings, "crm_keys", ",".join((
        _entry("sales-agent", _AGENT, "crm:read|crm:write|crm:contact"),
        _entry("intake", _INTAKE, "crm:write|agent:dm-archive:write|agent:dm-events:write|"
                                  "agent:notes:write"))))
    crm_keys._LOOKUP_CACHE.clear()
    app = FastAPI()
    register_error_handlers(app)
    for module in (crm_forms, crm_intake, crm_dm_archive, crm_contacts, crm_api):
        app.include_router(module.router)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield TestClient(app)


def _post(client: TestClient, path: str, body: dict[str, Any], key: str = _INTAKE) -> Any:
    return client.post(f"/crm/ingest/{path}", json=body, headers={"Authorization": f"Bearer {key}"})


def _get(client: TestClient, path: str) -> Any:
    """Read as the agent, past the 30 s the API reuses the list and the debts for."""
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    answer = client.get(f"/crm/v1/{path}",
                        headers={"Authorization": f"Bearer {_AGENT}"})
    assert answer.status_code == 200, answer.text
    return answer.json()


def _ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _touch(tg_id: int) -> dict[str, Any]:
    return {"kind": "bot_start", "source_ref": f"dm-{tg_id}", "source": "dm", "tg_id": tg_id,
            "name": "Борис", "occurred_at": _ago(60)}


def _message(tg_id: int, msg_id: int, author: str, minutes: int) -> dict[str, Any]:
    return {"chat_tg_id": tg_id, "msg_id": msg_id, "author": author, "text": "Здравствуйте",
            "sent_at": _ago(minutes)}


def _link() -> None:
    asyncio.run(linker.run_pass(full=True))


def test_a_touch_and_a_message_make_a_person_who_is_owed_a_reply(client: TestClient) -> None:
    tg = 9000000077
    dropped = _post(client, "dm-messages", {"items": [_message(tg, 1, "lead", 50)]}).json()
    assert (dropped["unknown"], dropped["inserted_or_ignored"]) == (1, 0)  # a stranger's chat

    assert _post(client, "touches", _touch(tg)).json()["recorded"] is True
    assert _post(client, "touches", _touch(tg)).json()["recorded"] is False  # a repeat
    batch = {"items": [_message(tg, 1, "lead", 50)],
             "chat_status": [{"tg_id": tg, "status": "covered", "covered_through": _ago(50)}]}
    for _ in range(2):  # the archiver may send the same page twice
        stored = _post(client, "dm-messages", batch).json()
        assert (stored["unknown"], stored["chat_status_stored"]) == (0, 1)
    _link()

    owed = [d for d in _get(client, "debts")["items"] if d["tg_ids"] == [tg]]
    assert [(d["kind"], d["display_name"], d["unanswered_inbound"]) for d in owed] \
        == [("reply", "Борис", 1)]
    _post(client, "dm-messages", {"items": [_message(tg, 2, "founder", 1)]})
    assert not [d for d in _get(client, "debts")["items"]
                if d["kind"] == "reply" and d["tg_ids"] == [tg]]


def test_contacts_off_stops_every_send_and_the_intake_goes_on(
        client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """CRM_CONTACTS=false – «Как остановить агента» of crm/README.md."""
    tg = 9000000081
    _post(client, "touches", _touch(tg))
    _post(client, "dm-messages", {"items": [_message(tg, 1, "lead", 50)]})
    _link()
    person = client.post("/crm/v1/persons:lookup", json={"tg_id": tg},
                         headers={"Authorization": f"Bearer {_AGENT}"}).json()["matches"][0]["person_id"]

    def reserve() -> int:
        return client.post(f"/crm/v1/persons/{person}/contact-events",
                           json={"channel": "founder_dm", "purpose": "reply", "text_sha256": "a" * 64},
                           headers={"Authorization": f"Bearer {_AGENT}",
                                    "Idempotency-Key": str(uuid.uuid4())}).status_code

    monkeypatch.setattr(settings, "crm_contacts", False)
    assert reserve() == 404
    stored = _post(client, "dm-messages", {"items": [_message(tg, 2, "lead", 1)]})
    assert (stored.status_code, stored.json()["unknown"]) == (200, 0)
    assert _post(client, "touches", _touch(tg + 1)).status_code == 200
    assert [d["unanswered_inbound"] for d in _get(client, "debts")["items"]
            if d["kind"] == "reply" and d["tg_ids"] == [tg]] == [2]

    monkeypatch.setattr(settings, "crm_contacts", True)
    assert reserve() == 201


def test_an_application_becomes_a_person_and_the_bot_binds_the_telegram(client: TestClient) -> None:
    created = _post(client, "applications", _FORM)
    assert created.status_code == 201, created.text
    bind = {"application_id": created.json()["id"], "tg_id": 9000000078, "tg_username": "anna_example"}
    assert _post(client, "applications/bind-tg", bind).json()["already_linked"] is False
    assert _post(client, "applications/bind-tg", bind).json()["already_linked"] is True
    other = _post(client, "applications/bind-tg", {**bind, "tg_id": 9000000079})
    assert other.status_code == 409 and other.json()["error"]["code"] == "TG_ALREADY_LINKED"
    _link()

    found = client.post("/crm/v1/persons:lookup", json={"tg_id": 9000000078},
                        headers={"Authorization": f"Bearer {_AGENT}"}).json()["matches"]
    assert len(found) == 1
    card = _get(client, f"persons/{found[0]['person_id']}")
    assert card["display_name"] == "Анна Пример" and card["stage"] == "form"


def test_consent_is_required_and_a_filled_honeypot_stores_nothing(client: TestClient,
                                                                  pg: PgCluster) -> None:
    assert _post(client, "applications", {**_FORM, "consent": False}).status_code == 400
    before = pg.value("select count(*) from crm_applications")
    assert _post(client, "applications", {**_FORM, "website": "http://spam.example"}).status_code == 201
    assert pg.value("select count(*) from crm_applications") == before


def test_the_ai_note_lands_on_the_application(client: TestClient, pg: PgCluster) -> None:
    aid = _post(client, "applications", {**_FORM, "email": "note@example.com"}).json()["id"]
    _post(client, "applications/bind-tg", {"application_id": aid, "tg_id": 9000000080})
    sent = _post(client, "notes", {"items": [
        {"tg_id": 9000000080, "note": "Просит условия", "temp": "warm"},
        {"tg_id": 9000000081, "note": "Нет такого человека", "temp": "cold"}]}).json()
    assert (sent["updated"], sent["unknown_tg_ids"]) == (1, [9000000081])
    assert pg.value(f"select ai_note from crm_applications where id = '{aid}'") == "Просит условия"


@pytest.mark.parametrize("path, body", [
    ("touches", {"kind": "bot_start"}), ("dm-messages", {"items": []}),
    ("dm-events", {"items": []}), ("notes", {"items": []})])
def test_the_intake_is_closed_to_a_wrong_key(client: TestClient, path: str,
                                             body: dict[str, Any]) -> None:
    assert _post(client, path, body, key="crmkey_unknown").status_code == 401
    if path != "touches":  # a touch takes crm:write, which the agent has
        assert _post(client, path, body, key=_AGENT).status_code == 403
