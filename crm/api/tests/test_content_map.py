"""The content map against the real API: a touch of the funnel bot → the card → what to offer →
the tag of the agent → another answer. The map itself is read by the MCP server
(crm/mcp/crm_mcp/content.py); its functions need nothing of the protocol, so they run here.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_contacts, crm_dm_archive, crm_forms, crm_keys, crm_lead_tags, crm_write, db
from app import crm_people_linker as linker
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import PgCluster, PgRestStub

_CRM = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_CRM / "mcp"))

from crm_mcp import content  # noqa: E402
from crm_mcp.compact import compact_person  # noqa: E402

EXAMPLE = content.load_map(_CRM / "content" / "content-map.example.json")
_KEY = "crmkey_test_content_agent"


@pytest.fixture
def client(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Every route of the way, one key with the rights of the sales agent and the intake."""
    monkeypatch.setattr(settings, "crm_keys",
                        f"sales-agent:{hashlib.sha256(_KEY.encode()).hexdigest()}:"
                        "crm:read|crm:write|crm:contact|agent:dm-archive:write")
    crm_keys._LOOKUP_CACHE.clear()
    app = FastAPI()
    register_error_handlers(app)
    for module in (crm_forms, crm_dm_archive, crm_write, crm_contacts, crm_api):
        app.include_router(module.router)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield TestClient(app)


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _post(client: TestClient, path: str, body: dict[str, Any]) -> Any:
    return client.post(path, json=body, headers={"Authorization": f"Bearer {_KEY}",
                                                 "Idempotency-Key": str(uuid.uuid4())})


def _card(client: TestClient, tg: int) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {_KEY}"}
    found = client.post("/crm/v1/persons:lookup", json={"tg_id": tg}, headers=headers).json()["matches"]
    assert len(found) == 1, found
    return client.get(f"/crm/v1/persons/{found[0]['person_id']}", headers=headers).json()


def _person(client: TestClient, tg: int, key: str) -> dict[str, Any]:
    """A person who took the material ``key`` from the bot five days ago and wrote after it."""
    touch = {"kind": "gift_claim", "source_ref": f"{key}:{tg}", "source": key, "tg_id": tg,
             "name": "Выдуманный", "occurred_at": _ago(5)}
    assert _post(client, "/crm/ingest/touches", touch).json()["recorded"] is True
    batch = {"items": [{"chat_tg_id": tg, "msg_id": 1, "author": "lead", "text": "Спасибо, полезно",
                        "sent_at": _ago(4)}],
             "chat_status": [{"tg_id": tg, "status": "covered", "covered_through": _ago(0)}]}
    assert _post(client, "/crm/ingest/dm-messages", batch).json()["unknown"] == 0
    asyncio.run(linker.run_pass(full=True))
    return _card(client, tg)


def _keys(card: dict[str, Any]) -> list[str]:
    return [c["key"] for c in content.suggest(EXAMPLE, card)["candidates"]]


def test_every_key_of_the_map_is_a_legal_source_and_a_legal_tag() -> None:
    for key in [*(m.key for m in EXAMPLE.materials), "a" * 44, "guide-123456"]:
        assert content._key(key) == key
        assert crm_forms._clean_source(key) == key
        assert crm_lead_tags.normalize_tag(f"got_{key}") == f"got_{key}"
    for material in EXAMPLE.materials:
        assert [crm_lead_tags.normalize_tag(p) for p in material.pains] == material.pains


def test_a_touch_shows_on_the_card_and_a_tag_changes_the_answer(client: TestClient) -> None:
    card = _person(client, 9000000501, "replies-guide")
    shown = compact_person(card)["acq_touches"]
    assert [(t["kind"], t["source"]) for t in shown] == [("gift_claim", "replies-guide")]
    assert _keys(card) == ["replies-video", "trial-lesson"]

    tagged = _post(client, f"/crm/v1/persons/{card['person_id']}/tags",
                   {"add": [{"kind": "custom", "tag": "got_replies-video"}]})
    assert tagged.status_code == 200, tagged.text
    card = _card(client, 9000000501)
    # The card says when the tag was set: that is the date the material was received.
    set_at = next(t["at"] for t in card["tags"] if t["tag"] == "got_replies-video")
    assert datetime.fromisoformat(set_at) > datetime.now(timezone.utc) - timedelta(minutes=5)
    assert _keys(card) == ["trial-lesson"]


def test_a_suggestion_is_no_way_around_a_contact_ban(client: TestClient, pg: PgCluster) -> None:
    card = _person(client, 9000000502, "start-checklist")
    pg.sql("insert into crm_dnc (person_id, channel, reason, set_by) "
           f"values ('{card['person_id']}', 'all', 'просил не писать', 'test')")
    assert _keys(_card(client, 9000000502)) == ["leads-table", "replies-guide"]
    refused = _post(client, f"/crm/v1/persons/{card['person_id']}/contact-events",
                    {"channel": "founder_dm", "purpose": "reply", "text_sha256": "0" * 64})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "CONTACT_BLOCKED")
