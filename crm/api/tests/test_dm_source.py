"""dm_source of the card: what brought a person to the DM, on a real database."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_dm_archive, crm_dm_source, crm_forms, crm_keys, db
from app import crm_people_linker as linker
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import SCHEMA, PgCluster, PgRestStub

_KEY = "crmkey_test_dm_source"
_TG = itertools.count(9000000701)


@pytest.fixture
def client(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """The intake and the card; one phrase of a button and a longer one that starts with it."""
    monkeypatch.setattr(settings, "crm_keys", f"agent:{hashlib.sha256(_KEY.encode()).hexdigest()}:"
                                              "crm:read|crm:write|agent:dm-archive:write")
    crm_keys._LOOKUP_CACHE.clear()
    pg.sql("insert into crm_dm_phrases (phrase, source) values ('Пишу с сайта', 'site_button'), "
           "('Пишу с сайта про счёт', 'site_invoice') on conflict do nothing")
    app = FastAPI()
    register_error_handlers(app)
    for module in (crm_forms, crm_dm_archive, crm_api):
        app.include_router(module.router)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield TestClient(app)


def _post(client: TestClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
    answer = client.post(path, json=body, headers={"Authorization": f"Bearer {_KEY}"})
    assert answer.status_code == 200, answer.text
    return answer.json()


def _card(client: TestClient, touches: list[tuple[str, str, str]],
          messages: list[dict[str, Any]]) -> dict[str, Any]:
    """A person with these touches (kind, source, day) and messages → their card."""
    tg = next(_TG)
    for kind, source, day in touches:
        _post(client, "/crm/ingest/touches", {"kind": kind, "source": source, "tg_id": tg,
              "source_ref": uuid.uuid4().hex, "occurred_at": f"2026-11-{day}T09:00:00Z"})
    if messages:
        _post(client, "/crm/ingest/dm-messages", {"items": [
            {"chat_tg_id": tg, "msg_id": n, "author": "lead", **m} for n, m in enumerate(messages, 1)]})
    asyncio.run(linker.run_pass(full=True))
    headers = {"Authorization": f"Bearer {_KEY}"}
    match, = client.post("/crm/v1/persons:lookup", json={"tg_id": tg}, headers=headers).json()["matches"]
    return client.get(f"/crm/v1/persons/{match['person_id']}", headers=headers).json()


def _said(text: str, day: str = "10") -> dict[str, Any]:
    return {"text": text, "sent_at": f"2026-11-{day}T12:00:00Z"}


def _short(card: dict[str, Any]) -> tuple[str, str] | None:
    found = card["dm_source"]
    return found and (found["source"], found["via"])


def test_the_text_of_a_button_wins_over_a_touch(client: TestClient) -> None:
    card = _card(client, [("bot_start", "reels", "01")],
                 [_said("пишу  с сайта: сколько стоит?"), _said("Ау", "11")])
    assert _short(card) == ("site_button", "button")
    assert card["dm_source"]["first_message_at"].startswith("2026-11-10T12:00:00")
    assert card["acq_source"] == "reels"


def test_without_a_button_it_is_the_last_touch_before_the_first_message(client: TestClient) -> None:
    card = _card(client, [("bot_start", "reels", "01"), ("gift_claim", "replies-guide", "09"),
                          ("bot_start", "youtube", "20")],
                 [_said("Добрый день"), _said("Пишу с сайта", "21")])
    assert _short(card) == ("replies-guide", "touch")
    assert card["acq_source"] == "reels"


def test_unknown_stays_unknown(client: TestClient) -> None:
    # Nobody wrote; the touch came after the message.
    assert _short(_card(client, [("bot_start", "reels", "01")], [])) is None
    assert _short(_card(client, [("bot_start", "reels", "20")], [_said("Добрый день")])) is None


def test_a_forward_is_not_the_words_of_the_person(client: TestClient, pg: PgCluster) -> None:
    card = _card(client, [("bot_start", "reels", "01")], [_said("Пишу с сайта")])
    assert _short(card) == ("site_button", "button")
    tg = card["identity"]["telegram"][0]["tg_id"]
    pg.sql(f"update crm_dm_messages set forwarded = true where chat_tg_id = {tg}")
    again = client.get(f"/crm/v1/persons/{card['person_id']}", headers={"Authorization": f"Bearer {_KEY}"})
    assert _short(again.json()) == ("reels", "touch")


@pytest.mark.parametrize(("text", "source"), [
    ("Пишу с сайта", "site_button"), ("ПИШУ С САЙТА.", "site_button"),
    ("Пишу с сайта про счет, помогите", "site_invoice"), ("Пишу с сайтами", None),
    ("Привет! Пишу с сайта", None), ("", None),
])
def test_a_phrase_is_the_start_of_the_message(text: str, source: str | None) -> None:
    phrases = {"Пишу с сайта": "site_button", "Пишу с сайта про счёт": "site_invoice"}
    assert crm_dm_source.match_phrase(text, phrases) == source


def test_spaces_do_not_make_a_phrase_longer() -> None:
    phrases = {"Пишу    с       сайта": "site_button", "Пишу с сайта про счёт": "site_invoice"}
    assert crm_dm_source.match_phrase("Пишу с сайта про счёт", phrases) == "site_invoice"


def test_one_phrase_with_two_sources_is_no_answer(caplog: pytest.LogCaptureFixture) -> None:
    """The same words spelled twice: naming either button would be a guess."""
    twice = {"Пишу с сайта": "site_button", "пишу  с сайта": "landing"}
    assert crm_dm_source.match_phrase("Пишу с сайта", twice) is None
    assert "landing, site_button" in caplog.text
    assert crm_dm_source.match_phrase("Пишу с сайта", dict.fromkeys(twice, "site_button")) == "site_button"


def test_the_update_adds_the_column_an_old_archive_lacks(client: TestClient, pg: PgCluster) -> None:
    pg.sql("alter table crm_dm_messages drop column forwarded")
    update = (SCHEMA / "10_dm_source.sql").read_text(encoding="utf-8")
    for _ in range(2):
        pg.sql(update)
    pg.rest().forget()
    assert _short(_card(client, [("bot_start", "reels", "01")], [_said("Пишу с сайта")])) == ("site_button", "button")


def test_a_database_without_the_update_still_gives_the_card(client: TestClient, pg: PgCluster) -> None:
    """The API was updated, db/install.sh was not run again."""
    pg.sql("alter function crm_dm_source_facts(bigint[]) rename to crm_dm_source_facts_off")
    try:
        assert _card(client, [("bot_start", "reels", "01")], [_said("Пишу с сайта")])["dm_source"] is None
    finally:
        pg.sql("alter function crm_dm_source_facts_off(bigint[]) rename to crm_dm_source_facts")
