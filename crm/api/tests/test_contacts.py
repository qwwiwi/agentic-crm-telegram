"""Contacts and the server's anti-spam (reserve_contact / finish_contact). The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.

DNC → 403; never wrote → NEVER_WROTE (any purpose); an unarchived chat without evidence →
INBOUND_UNKNOWN; the person wrote last → 201 at 03:00 MSK; our answer given → silence
rules; closed / postponed / bought; the second follow-up → FOLLOWUP_LIMIT; TOO_SOON;
19:00 MSK → OUTSIDE_WINDOW; DAILY_CAP; one follow-up → 201. Two parallel reservations
(exactly one passes), expiry, PATCH sent / failed, the reconciliation by text_sha256
(confirmed / unlogged_outbound in /debts), inbound by e-mail, override only for
crm:founder, flags, scopes, idempotency.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import (
    crm_api, crm_contacts, crm_dm_archive, crm_intake, crm_keys, crm_write, db, main, ratelimit,
)
from app.config import settings
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_write.router)
app.include_router(crm_contacts.router)
app.include_router(crm_api.router)
app.include_router(crm_intake.router)
app.include_router(crm_dm_archive.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_AGENT = "crmkey_test_alpha_secret"
_WRITER = "crmkey_test_writer_secret"
_OWNER = "crmkey_test_owner_secret"
TG_ZOYA = 7105
REG_ZOYA = "00000000-0000-4000-8000-0000000ff002"
# Anna (the cast) wrote last on 2026-11-06 10:05 UTC (13:05 MSK).
ANNA_IN = "2026-11-06T10:05:00+00:00"
# A postpone date the API accepts on any run day: it must lie in
# (today, today + 180 days] by the real UTC date (crm_write._check_status).
_UNTIL = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _h(key: str = _AGENT, idem: str | None = "new") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {key}"}
    if idem is not None:
        headers["Idempotency-Key"] = str(uuid.uuid4()) if idem == "new" else idem
    return headers


def _at(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_contacts", True)
    monkeypatch.setattr(settings, "crm_keys",
                        f"alpha:{_sha(_AGENT)}:crm:read|crm:write|crm:contact,"
                        f"writer:{_sha(_WRITER)}:crm:read|crm:write,"
                        f"owner-screen:{_sha(_OWNER)}:crm:read|crm:contact|crm:founder")
    monkeypatch.setattr(settings, "crm_keys", f"{settings.crm_keys},{fx.BOT_ENTRY}")
    # The archive then keeps no bot-only chat: the cast's «unknown coverage» person.
    monkeypatch.setattr(settings, "crm_person_reads", False)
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
    # The archive holds every message of ours: the watcher's founder stamp is our
    # archived 2 (the shared cast's later stamp would be a second turn of
    # that silence – a follow-up of the archive model; test_stamp_*).
    pg.sql("update crm_applications set last_founder_msg_at = '2026-11-05T09:30:00+00:00' "
           f"where id = '{fx.APP_ANNA}'")
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield ids


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``clock("2026-11-07T00:00:00+00:00")`` pins the anti-spam clock."""
    def pin(raw: str) -> None:
        monkeypatch.setattr(crm_contacts, "_now", lambda: _at(raw))
    return pin


def _q(pg: PgCluster, sql: str) -> Any:
    out = pg.value(sql)
    return json.loads(out) if out[:1] in ("{", "[") else out


def _reserve(pid: str, key: str = _AGENT, idem: str | None = "new", **body: Any) -> Any:
    payload = {"channel": "founder_dm", "purpose": "reply", "text_sha256": _sha("hi"), **body}
    return client.post(f"{_BASE}/persons/{pid}/contact-events", json=payload,
                       headers=_h(key, idem))


def _code(r: Any) -> str | None:
    return r.json().get("error", {}).get("code") if r.status_code >= 400 else None


def _dm(pg: PgCluster, chat: int, msg_id: int, author: str, text: str, sent_at: str) -> None:
    pg.sql(fx.dm_sql(chat, msg_id, author, text, sent_at))


def _anna_answered(pg: PgCluster, at: str = "2026-11-06T10:30:00+00:00") -> None:
    """Our archived answer to Anna's last message: one turn after her inbound."""
    _dm(pg, fx.TG_ANNA, 4, "founder", "Стоимость – на сайте", at)
    pg.sql(f"update crm_applications set last_founder_msg_at = '{at}', "
           f"last_sender = 'founder' where id = '{fx.APP_ANNA}'")


def _patch(event_id: int, key: str = _AGENT, **body: Any) -> Any:
    return client.patch(f"{_BASE}/contact-events/{event_id}", json=body, headers=_h(key))


def _note(tg: int, needs_reply: bool | None, last_lead_msg_at: str | None = None,
          last_lead_msg_id: int | None = None) -> None:
    """The watcher's AI note (/crm/ingest/notes), as the real watcher posts it."""
    item: dict[str, Any] = {"tg_id": tg, "note": "заметка", "temp": "warm"}
    if needs_reply is not None:
        item["needs_reply"] = needs_reply
    if last_lead_msg_at is not None:
        item["last_lead_msg_at"] = last_lead_msg_at
    if last_lead_msg_id is not None:
        item["last_lead_msg_id"] = last_lead_msg_id
    r = client.post("/crm/ingest/notes", json={"items": [item]},
                    headers=fx.BOT)
    assert r.status_code == 200, r.text


def _lead_wrote(pg: PgCluster, msg_id: int, text: str, at: str, chat: int = fx.TG_ANNA) -> None:
    """The person's archived message + the dialog stamps the watcher writes."""
    _dm(pg, chat, msg_id, "lead", text, at)
    if chat == fx.TG_ANNA:
        pg.sql(f"update crm_applications set last_lead_msg_at = '{at}', "
               f"last_sender = 'lead' where id = '{fx.APP_ANNA}'")


def _dm_batch(items: list[dict[str, Any]]) -> None:
    r = client.post("/crm/ingest/dm-messages", json={"items": items},
                    headers=fx.BOT)
    assert r.status_code == 200, r.text


# ── text hash ────────────────────────────────────────────────────────────────

def test_text_sha256_normalises_nfc_trim_and_spaces() -> None:
    base = crm_contacts.text_sha256("Привет, Анна!  Ссылка ниже")
    assert base == hashlib.sha256("Привет, Анна! Ссылка ниже".encode()).hexdigest()
    assert crm_contacts.text_sha256("  Привет,\nАнна!\tСсылка   ниже \n") == base
    # «й» composed (NFC) and decomposed (NFD) hash the same.
    assert crm_contacts.text_sha256("й") == crm_contacts.text_sha256("й")


# ── flags, scopes, validation, idempotency ───────────────────────────────────

def test_flag_off_is_404(people: dict[str, str], monkeypatch: pytest.MonkeyPatch,
                         pg: PgCluster) -> None:
    monkeypatch.setattr(settings, "crm_contacts", False)
    assert _reserve(people["anna"]).status_code == 404
    assert _patch(1, state="failed").status_code == 404
    assert pg.value("select count(*) from crm_contact_permits") == "0"
    # The real app registers the router before the F0 catch-all.
    monkeypatch.setattr(settings, "crm_contacts", True)
    r = TestClient(main.app).post(f"{_BASE}/persons/{people['boris']}/contact-events",
                                  json={"channel": "founder_dm", "purpose": "reply",
                                        "text_sha256": _sha("x")}, headers=_h())
    assert r.status_code == 409 and _code(r) == "NEVER_WROTE"


def test_scope_contact_required_and_keys(people: dict[str, str], clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], key=_WRITER)
    assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE"
    assert _reserve(people["anna"], key="wrong").status_code == 401
    r = _reserve(people["anna"], idem=None)
    assert r.status_code == 400 and _code(r) == "IDEMPOTENCY_KEY_REQUIRED"


@pytest.mark.parametrize("body,field", [
    ({"purpose": None}, "purpose"),
    ({"text_sha256": None}, "text_sha256"),
    ({"text_sha256": "ABC"}, "text_sha256"),
    ({"parts": 3}, "parts"),
    ({"channel": "sms"}, "channel"),
    ({"ref": "msg-1"}, "ref"),
    ({"seen_inbound_msg_id": 5}, "chat_tg_id"),
    ({"override_reason": "x"}, "override_reason"),
    ({"unknown": 1}, "extra_forbidden"),
])
def test_validation_errors_carry_no_input(people: dict[str, str], body: dict[str, Any],
                                          field: str) -> None:
    payload = {"channel": "founder_dm", "purpose": "reply", "text_sha256": _sha("hi"), **body}
    payload = {k: v for k, v in payload.items() if v is not None}
    r = client.post(f"{_BASE}/persons/{people['anna']}/contact-events", json=payload,
                    headers=_h())
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert field in json.dumps(r.json()["error"].get("details"))
    assert "msg-1" not in r.text


def test_idempotent_replay_and_reuse(people: dict[str, str], pg: PgCluster,
                                     clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    idem = str(uuid.uuid4())
    first = _reserve(people["anna"], idem=idem)
    assert first.status_code == 201, first.text
    # A replay on another day answers what was granted then.
    clock("2026-11-09T16:00:00+00:00")
    again = _reserve(people["anna"], idem=idem)
    assert again.status_code == 201 and again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    r = _reserve(people["anna"], idem=idem, purpose="service")
    assert r.status_code == 422 and _code(r) == "IDEMPOTENCY_KEY_REUSED"
    assert pg.value("select count(*) from crm_contact_permits") == "1"


# ── Each rule in turn ──────────────────────────────────────────────────────────

def test_row1_dnc_blocks_every_purpose_and_override(people: dict[str, str], pg: PgCluster,
                                                    clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    pid = people["anna"]
    pg.sql("insert into crm_dnc (person_id, channel, set_by) "
           f"values ('{pid}', 'founder_dm', 'founder')")
    for body in ({}, {"purpose": "followup"}):
        r = _reserve(pid, **body)
        assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED", r.text
    r = _reserve(pid, key=_OWNER, override=True, override_reason="владелец просил")
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED"
    # DNC on another channel does not block e-mail; «all» blocks everything.
    r = _reserve(pid, channel="email")
    assert _code(r) != "CONTACT_BLOCKED"
    pg.sql(f"update crm_dnc set lifted_at = now(), lifted_by = 'founder'; "
           f"insert into crm_dnc (person_id, channel, set_by) values ('{pid}', 'all', 'f')")
    assert _code(_reserve(pid, channel="email")) == "CONTACT_BLOCKED"


def test_row1_bot_opt_out_blocks(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    pg.sql(f"update crm_bot_users set opted_out = true where tg_id = {fx.TG_ANNA}")
    r = _reserve(people["anna"])
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED"


@pytest.mark.parametrize("purpose", ["reply", "followup", "first_touch", "service",
                                     "payment_reminder"])
def test_row2_never_wrote_any_purpose(people: dict[str, str], purpose: str,
                                      clock: Any) -> None:
    clock("2026-11-07T09:00:00+00:00")  # 12:00 MSK: the window is not the reason
    r = _reserve(people["boris"], purpose=purpose)
    assert r.status_code == 409 and _code(r) == "NEVER_WROTE", r.text


def _zoya(pg: PgCluster) -> str:
    """A person whose only chat the DM archive does not keep (coverage unknown):
    a bot user – a people-layer Telegram id, archived only with CRM_PERSON_READS
    (off here), as the archive guard rules (a webinar registrant's chat is
    archived since R5)."""
    pg.sql("insert into crm_bot_users (tg_id, username, first_seen, last_seen) values "
           f"({TG_ZOYA}, 'zoya_bot', '2026-11-01T08:00:00+00:00', "
           "'2026-11-01T08:00:00+00:00');")
    pg.sql("select crm_link_batch(1000, true)")
    return pg.value("select crm_person_root(person_id) from crm_person_links "
                    f"where source_table = 'crm_bot_users' and source_id = '{TG_ZOYA}'")


def _kira(pg: PgCluster) -> str:
    """A webinar registrant whose chat the archive keeps, and whose only
    inbound is the registration's first-message stamp (dm_contacted_at)."""
    pg.sql("insert into crm_registrations (id, event, source, name, email, tg_id, "
           f"tg_linked_at, dm_contacted_at, consent_at, created_at) values ('{REG_ZOYA}', "
           f"'webinar-1', 'web', 'Кира', 'kira@example.com', {TG_ZOYA}, "
           "'2026-11-01T08:00:00+00:00', '2026-11-06T20:00:00+00:00', now(), "
           "'2026-11-01T08:00:00+00:00');")
    pg.sql("select crm_link_batch(1000, true)")
    return pg.value("select crm_person_root(person_id) from crm_person_links "
                    f"where source_table = 'crm_registrations' and source_id = '{REG_ZOYA}'")


def test_registrant_chat_is_archived_but_a_stamp_alone_is_unknown(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The archive admits a registrant's chat, but nothing of it is archived
    (coverage unknown) and her only inbound is the first-message
    stamp: no archived proof of it (reply_unknown) – neither a reply nor an
    initiative without the agent's evidence."""
    clock("2026-11-07T11:00:00+00:00")  # 14:00 MSK: inside the window
    kira = _kira(pg)
    card = client.get(f"{_BASE}/persons/{kira}", headers=_h(idem=None)).json()["reply_debt"]
    assert (card["coverage"], card["owes_reply"], card["reply_unknown"]) == (
        "unknown", False, True)
    for purpose in ("reply", "followup", "first_touch"):
        r = _reserve(kira, purpose=purpose)
        assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", (purpose, r.text)
    # Her archived message is the proof: a reply.
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    r = _reserve(kira)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_row3_inbound_unknown_without_evidence(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    card = client.get(f"{_BASE}/persons/{zoya}", headers=_h(idem=None)).json()
    assert card["reply_debt"]["coverage"] == "unknown"
    r = _reserve(zoya)
    assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN"
    assert r.json()["error"]["details"] == {"need": "seen_inbound_msg_id"}
    # Vera has no Telegram at all: unknown too (never «never wrote»).
    assert _code(_reserve(people["vera"])) == "INBOUND_UNKNOWN"
    # Evidence: the agent read the person's message 7 in chip (newer than the
    # archive) → a reply at 03:00 MSK passes.
    r = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p "
                 f"where id = '{r.json()['permit_id']}'")
    assert (row["evidence_chat_tg_id"], row["evidence_msg_id"]) == (TG_ZOYA, 7)
    # A chat that is not the person's → 422.
    r = _reserve(zoya, chat_tg_id=fx.TG_ANNA, seen_inbound_msg_id=9)
    assert r.status_code == 422 and _code(r) == "CONTACT_NOT_OF_PERSON"


def test_row3_old_evidence_is_not_evidence(people: dict[str, str], pg: PgCluster,
                                           clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    # Her 7 is archived and answered by our 8: no debt the archive proves, and
    # 7 (not newer than the archive) is no evidence of a newer inbound.
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    _dm(pg, TG_ZOYA, 8, "founder", "Добрый вечер", "2026-11-06T20:05:00+00:00")
    r = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 409 and _code(r) == "INBOUND_NOT_NEW", r.text


@pytest.mark.parametrize("purpose", ["reply", "followup"])
def test_third_reservation_after_two_sent_replies_has_honest_policy_refusal(
        people: dict[str, str], pg: PgCluster, clock: Any, purpose: str) -> None:
    """An unarchived bot-only chat: inbound 5 -> sent 6, inbound 7 -> sent 8.
    Reusing inbound 7 with a current last-message view must not request a field
    already supplied, or reopen a reply. No questionnaire or archived DM exists.
    """
    pid = _zoya(pg)
    for minute, inbound, outgoing in ((0, 5, 6), (1, 7, 8)):
        clock(f"2026-11-07T00:0{minute}:00+00:00")
        r = _reserve(pid, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=inbound,
                     seen_last_msg_id=inbound, text_sha256=_sha(f"reply-{inbound}"))
        assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
        sent = _patch(r.json()["contact_event_id"], state="sent", chat_tg_id=TG_ZOYA,
                      msg_ids=[outgoing])
        assert sent.status_code == 200, sent.text
    clock("2026-11-07T00:02:00+00:00")
    r = _reserve(pid, purpose=purpose, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7,
                 seen_last_msg_id=8, text_sha256=_sha("third-message"))
    assert r.status_code == 409 and _code(r) == "INBOUND_NOT_NEW", r.text
    assert "was supplied" in r.json()["error"]["message"]
    assert r.json()["error"]["details"] == {"need": "new_unanswered_inbound"}
    assert pg.value("select count(*) from crm_contact_permits") == "2"
    assert pg.value("select count(*) from crm_contact_permits where state = 'sent'") == "2"
    metrics = _q(pg, "select crm_agent_metrics(now() - interval '1 day', "
                     "now() + interval '1 day', null, null, now())")
    assert sum(row["antispam"]["by_code"].get("INBOUND_NOT_NEW", 0)
               for row in metrics["rows"]) == 1
    assert sum(row["antispam"]["by_rule"].get("evidence", 0)
               for row in metrics["rows"]) == 1


def test_supplied_archived_inbound_does_not_unlock_an_initiative(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The fallback must distinguish supplied evidence too (tg_owes=true)."""
    clock("2026-11-07T11:00:00+00:00")
    pid = _zoya(pg)
    _dm(pg, TG_ZOYA, 7, "lead", "Question", "2026-11-07T10:00:00+00:00")
    for purpose in ("followup", "first_touch"):
        r = _reserve(pid, purpose=purpose, chat_tg_id=TG_ZOYA,
                     seen_inbound_msg_id=7, seen_last_msg_id=7)
        assert r.status_code == 409 and _code(r) == "INBOUND_NOT_NEW", r.text
    r = _reserve(pid, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7, seen_last_msg_id=7)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


@pytest.mark.parametrize("purpose", ["reply", "service", "payment_reminder"])
def test_row4_person_wrote_last_any_hour(people: dict[str, str], pg: PgCluster,
                                         clock: Any, purpose: str) -> None:
    """The person wrote last, 03:00 MSK → 201 (and 23:00 MSK)."""
    for now in ("2026-11-07T00:00:00+00:00", "2026-11-06T20:00:00+00:00"):
        clock(now)
        pg.sql("truncate crm_contact_permits cascade")
        r = _reserve(people["anna"], purpose=purpose, parts=2)
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["state"] == "reserved" and body["rule"] == "reply"
        assert body["purpose"] == purpose and body["parts"] == 2
        assert _at(body["expires_at"]) == _at(now).replace(minute=10)
        assert body["policy"]["owes_reply"] is True
        assert body["policy"]["turns_since_inbound"] == 0
        ev = _q(pg, "select row_to_json(e) from crm_events e "
                    f"where id = {body['contact_event_id']}")
        assert ev["kind"] == "contact_reserved" and ev["actor"] == "alpha"
        assert ev["channel"] == "founder_dm" and ev["text_sha256"] == _sha("hi")


def test_row4_reply_to_a_closed_person_passes(people: dict[str, str], clock: Any) -> None:
    """Ira (declined by the AI) wrote last: a reply passes, a follow-up does not."""
    clock("2026-11-07T00:00:00+00:00")
    assert _reserve(people["ira"]).status_code == 201
    r = _reserve(people["ira"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "PERSON_CLOSED"


def test_row5_after_our_answer_the_silence_rules_apply(people: dict[str, str], pg: PgCluster,
                                                       clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    first = _reserve(people["anna"])
    assert first.status_code == 201
    # The reservation is our turn: a second «reply» is an initiative now.
    r = _reserve(people["anna"])
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_row4_closing_ack_is_an_initiative(people: dict[str, str], pg: PgCluster,
                                           clock: Any) -> None:
    """After «спасибо» at 23:00 MSK → OUTSIDE_WINDOW (the ack needs no answer)."""
    _note(fx.TG_ANNA, False, ANNA_IN)
    clock("2026-11-06T20:00:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 422 and _code(r) == "OUTSIDE_WINDOW", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-07T07:00:00+00:00")


def test_row6_postponed_and_closed(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T11:00:00+00:00")
    _anna_answered(pg)
    pid = people["anna"]
    pg.sql("insert into crm_state (person_id, status, status_reason, status_until, "
           f"status_source, version) values ('{pid}', 'postponed', 'not_now', '2026-12-01', "
           "'agent', 1)")
    r = _reserve(pid, purpose="followup")
    assert r.status_code == 409 and _code(r) == "PERSON_POSTPONED"
    pg.sql(f"update crm_state set status = 'no_response', status_until = null "
           f"where person_id = '{pid}'")
    r = _reserve(pid, purpose="followup")
    assert r.status_code == 409 and _code(r) == "PERSON_CLOSED"
    # Boris (founder-declined) never wrote: row 2 comes first.
    assert _code(_reserve(people["boris"], purpose="followup")) == "NEVER_WROTE"


def test_row7_bought_no_outreach(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T11:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 1, "lead", "Оплатил", "2026-11-05T10:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 2, "founder", "Спасибо!", "2026-11-05T10:10:00+00:00")
    r = _reserve(people["gleb"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "PERSON_BOUGHT_NO_OUTREACH", r.text


def test_row8_second_followup_is_followup_limit(people: dict[str, str], pg: PgCluster,
                                                clock: Any) -> None:
    """The second follow-up to a silent person → FOLLOWUP_LIMIT (also as a
    payment_reminder)."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")  # 14:00 MSK, 24.5 h after our answer
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-09T11:00:00+00:00")
    for purpose in ("followup", "payment_reminder", "reply", "first_touch"):
        r = _reserve(people["anna"], purpose=purpose)
        assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", (purpose, r.text)
        details = r.json()["error"]["details"]
        assert details["turns_since_inbound"] == 2
        assert _at(details["last_inbound_at"]) == _at(ANNA_IN)


def test_row8_archived_messages_count_two_parts_one_turn(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    # A 2nd part within 2 minutes is the same turn: one follow-up is still due.
    _dm(pg, fx.TG_ANNA, 5, "founder", "И ещё", "2026-11-06T10:31:00+00:00")
    clock("2026-11-07T11:00:00+00:00")
    assert _reserve(people["anna"], purpose="followup").status_code == 201
    pg.sql("truncate crm_contact_permits cascade")
    # A message sent past the API later is a turn of its own → the limit.
    _dm(pg, fx.TG_ANNA, 6, "founder", "Напоминаю", "2026-11-06T14:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT"


def test_row9_too_soon(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T09:00:00+00:00")  # 12:00 MSK, 22.5 h after our answer
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    details = r.json()["error"]["details"]
    assert _at(details["next_allowed_at"]) == _at("2026-11-07T10:30:00+00:00")
    assert _at(details["last_outbound_at"]) == _at("2026-11-06T10:30:00+00:00")


def test_row10_followup_at_19_msk_is_outside_window(people: dict[str, str], pg: PgCluster,
                                                    clock: Any) -> None:
    """A follow-up at 19:00 MSK → OUTSIDE_WINDOW, next 10:00 MSK."""
    _anna_answered(pg)
    clock("2026-11-07T16:00:00+00:00")  # 19:00 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 422 and _code(r) == "OUTSIDE_WINDOW", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-08T07:00:00+00:00")
    clock("2026-11-08T06:59:00+00:00")  # 09:59 MSK
    assert _code(_reserve(people["anna"], purpose="followup")) == "OUTSIDE_WINDOW"
    clock("2026-11-08T07:00:00+00:00")  # 10:00 MSK
    assert _reserve(people["anna"], purpose="followup").status_code == 201


def test_row11_daily_cap_of_the_key(people: dict[str, str], pg: PgCluster,
                                    clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pg.sql("update crm_policy set key_followups_per_day = 1")
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, created_at, expires_at, sent_at) values "
           f"('{people['ira']}', 'alpha', 'followup', 'followup', 'founder_dm', '{_sha('y')}', "
           "'sent', '2026-11-07T08:00:00Z', '2026-11-07T08:10:00Z', '2026-11-07T08:01:00Z')")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    # Next: 24 h after the oldest follow-up of the key, inside the window.
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-08T08:00:00+00:00")
    assert int(r.headers["retry-after"]) == 21 * 3600
    # Another key is not capped by alpha's follow-ups.
    r = _reserve(people["anna"], key=_OWNER, purpose="followup")
    assert r.status_code == 201, r.text


def test_row11_one_followup_per_person_a_day(people: dict[str, str], pg: PgCluster,
                                             clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201
    assert _patch(r.json()["contact_event_id"], state="sent", chat_tg_id=fx.TG_ANNA,
                  msg_ids=[7]).status_code == 200
    # «Спасибо» (an ack: no answer needed) → a new initiative the same day: the
    # follow-up cooldown (a week) refuses it before the daily cap.
    _lead_wrote(pg, 8, "Спасибо", "2026-11-07T11:30:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-07T11:30:00+00:00")
    clock("2026-11-07T12:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text


def test_row12_one_followup_passes_as_followup(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T14:55:00+00:00")  # 17:55 MSK
    r = _reserve(people["anna"], purpose="payment_reminder", draft_note="напоминание")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["rule"] == "followup" and body["purpose"] == "followup"
    # The reservation ends with the window (18:00 MSK), not at +10 min.
    assert _at(body["expires_at"]) == _at("2026-11-07T15:00:00+00:00")
    assert body["policy"]["turns_since_inbound"] == 1
    ev = _q(pg, f"select payload from crm_events where id = {body['contact_event_id']}")
    assert ev["requested_purpose"] == "payment_reminder" and ev["rule"] == "followup"


TG_ANNA_ORDER = 7106
ORDER_ANNA_TG = "00000000-0000-4000-8000-0000000aa101"


def test_eligible_chat_with_an_empty_archive_allows_no_initiative(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Anna's answered chat plus a second Telegram id the archive
    guard admits (an order's bind_tg merged into her) with nothing archived and
    no watcher stamp: an unanswered message there may predate the archive – no
    follow-up without the agent's evidence. A message archived there makes the
    chat's tail complete: the follow-up passes."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")  # 14:00 MSK: inside the window
    pg.sql(fx.order_sql(ORDER_ANNA_TG, email="anna.pay@example.com", tg=TG_ANNA_ORDER,
                        application_id=None, status="created",
                        created="2026-11-06T09:00:00+00:00")
           + "select crm_link_batch(1000, true);")
    other = pg.value("select crm_person_root(person_id) from crm_person_links where "
                     f"source_table = 'crm_orders' and source_id = '{ORDER_ANNA_TG}'")
    out = pg.value(f"select crm_person_merge('{people['anna']}', '{other}', 'owner:1', 'test')")
    assert json.loads(out)["status"] == "merged", out
    card = client.get(f"{_BASE}/persons/{people['anna']}",
                      headers=_h(idem=None)).json()["reply_debt"]
    assert (card["coverage"], card["owes_reply"]) == ("unknown", False)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", r.text
    _dm(pg, TG_ANNA_ORDER, 1, "lead", "Оплатил с другого", "2026-11-06T09:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text


def test_stale_view(people: dict[str, str], clock: Any) -> None:
    """Our archived message 2 is newer than what the agent saw (1)."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=1)
    assert r.status_code == 409 and _code(r) == "STALE_VIEW"
    assert r.json()["error"]["details"] == {"chat_tg_id": fx.TG_ANNA, "msg_id": 2}
    assert _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=3).status_code == 201


def test_duplicate_text_is_a_warning(people: dict[str, str], clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    first = _reserve(people["anna"])
    assert first.json()["warnings"] == []
    assert _patch(first.json()["contact_event_id"], state="failed").status_code == 200
    # A failed send is no turn and no duplicate.
    again = _reserve(people["anna"])
    assert again.status_code == 201 and again.json()["warnings"] == []
    clock("2026-11-07T00:01:00+00:00")
    # A founder key is soft since the same text while the earlier
    # permit is still reserved is refused …
    r = _reserve(people["anna"], key=_OWNER, override=True, override_reason="тест")
    assert r.status_code == 409 and _code(r) == "DUPLICATE_TEXT", r.text
    # … and once it is finished and not minutes old, a warning – an object there.
    assert _patch(again.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-07T02:00:00+00:00")
    r = _reserve(people["anna"], key=_OWNER, override=True, override_reason="тест")
    assert r.status_code == 201, r.text
    assert [w["code"] for w in r.json()["warnings"]] == ["DUPLICATE_TEXT"]


def test_override_only_founder_and_journaled(people: dict[str, str], pg: PgCluster,
                                             clock: Any) -> None:
    clock("2026-11-07T16:00:00+00:00")
    r = _reserve(people["boris"], override=True, override_reason="владелец сам решил")
    assert r.status_code == 403 and _code(r) == "FORBIDDEN_SCOPE"
    r = _reserve(people["boris"], key=_OWNER, override=True, override_reason="владелец сам решил")
    assert r.status_code == 201 and r.json()["rule"] == "override", r.text
    ev = _q(pg, "select row_to_json(e) from crm_events e "
                f"where id = {r.json()['contact_event_id']}")
    assert ev["actor_kind"] == "founder" and ev["payload"]["override"] is True
    assert ev["payload"]["override_reason"] == "владелец сам решил"
    audit = _q(pg, "select row_to_json(a) from crm_audit a order by id desc limit 1")
    assert audit["key_name"] == "owner-screen" and audit["status"] == 201


# ── concurrency: two parallel reservations → exactly one passes ──────────────

def test_parallel_reservations_one_passes_db_lock(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """A holds the person lock in an open transaction; B (through the API) waits
    on it, then sees A's permit and is refused."""
    clock("2026-11-07T00:00:00+00:00")
    pid = people["anna"]
    facts = json.dumps({"tg_last_inbound_at": ANNA_IN, "tg_owes": True, "coverage": "known",
                        "status": "open"})
    ctx = json.dumps({"actor": "other", "actor_kind": "agent", "key_name": "other",
                      "now": "2026-11-07T00:00:00+00:00"})
    req = json.dumps({"channel": "founder_dm", "purpose": "reply", "text_sha256": _sha("a")})
    out: dict[str, Any] = {}

    def holder() -> None:
        out["a"] = pg.sql(f"begin; select crm_reserve_contact('{pid}', '{req}', "
                          f"'{facts}', '{ctx}'); select pg_sleep(1.5); commit;", check=False)

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.5)
    started = time.monotonic()
    r = _reserve(pid)
    waited = time.monotonic() - started
    t.join()
    assert out["a"].returncode == 0, out["a"].stderr
    assert '"rule": "reply"' in out["a"].stdout
    assert waited >= 0.5  # B waited for A's lock
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_parallel_reservations_through_the_api(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    pid = people["anna"]
    results: list[int] = []
    lock = threading.Lock()
    gate = threading.Barrier(4)

    def call() -> None:
        own = TestClient(app, raise_server_exceptions=False)
        gate.wait()
        r = own.post(f"{_BASE}/persons/{pid}/contact-events",
                     json={"channel": "founder_dm", "purpose": "reply",
                           "text_sha256": _sha("par")}, headers=_h())
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=call) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [201, 409, 409, 409], results
    assert pg.value("select count(*) from crm_contact_permits") == "1"


# ── expiry and PATCH ─────────────────────────────────────────────────────────

def test_expired_without_reconciliation_counts_as_a_turn(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"])
    clock("2026-11-07T00:11:00+00:00")
    r2 = _reserve(people["anna"])
    assert _code(r2) == "TOO_SOON"
    assert pg.value(f"select state from crm_contact_permits "
                    f"where id = '{r.json()['permit_id']}'") == "expired"
    # The archive read past expires_at + 20 min without our message: no turn.
    resp = client.post("/crm/ingest/dm-messages", headers=fx.BOT,
                       json={"items": [{"chat_tg_id": fx.TG_ANNA, "msg_id": 9, "author": "lead",
                                        "text": "Алло?", "sent_at": "2026-11-07T00:40:00+00:00"}]})
    assert resp.status_code == 200, resp.text
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert row["state"] == "expired" and row["reconciled_at"] is not None
    clock("2026-11-07T00:45:00+00:00")
    r3 = _reserve(people["anna"])
    assert r3.status_code == 201 and r3.json()["rule"] == "reply", r3.text


def test_patch_sent_failed_and_closed(people: dict[str, str], pg: PgCluster,
                                      clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    r = _patch(eid, key=_WRITER, state="sent")
    assert r.status_code == 403
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_BORIS, msg_ids=[10])
    assert r.status_code == 422 and _code(r) == "CONTACT_NOT_OF_PERSON"
    r = _patch(eid, state="sent", msg_ids=[10])
    assert r.status_code == 422
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[10])
    assert r.status_code == 200 and r.json()["state"] == "sent" and r.json()["changed"] is True
    assert r.json()["msg_ids"] == [10]
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[10])
    assert r.status_code == 200 and r.json()["changed"] is False
    r = _patch(eid, state="failed")
    assert r.status_code == 409 and _code(r) == "CONTACT_EVENT_CLOSED"
    assert _patch(999999, state="failed").status_code == 404
    kinds = _q(pg, "select json_agg(kind order by id) from crm_events "
                   f"where person_id = '{people['anna']}'")
    assert kinds == ["contact_reserved", "contact_sent"]


def test_patch_sent_with_archived_msg_confirms(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    _dm(pg, fx.TG_ANNA, 11, "founder", "hi", "2026-11-07T00:01:00+00:00")
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[11])
    assert r.status_code == 200 and r.json()["state"] == "confirmed"


# ── reconciliation by text_sha256 and /debts ─────────────────────────────────

def test_reconcile_confirms_by_hash_and_reports_unlogged(people: dict[str, str], pg: PgCluster,
                                                         clock: Any,
                                                         monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
    clock("2026-11-07T00:00:00+00:00")
    text = "Подробности по ссылке,  она ниже"
    r = _reserve(people["anna"], text_sha256=crm_contacts.text_sha256(text), parts=2)
    assert r.status_code == 201
    eid = r.json()["contact_event_id"]
    items = [
        {"chat_tg_id": fx.TG_ANNA, "msg_id": 20, "author": "founder", "text": text,
         "sent_at": "2026-11-07T00:02:00+00:00"},
        {"chat_tg_id": fx.TG_ANNA, "msg_id": 21, "author": "founder", "text": "https://pay",
         "sent_at": "2026-11-07T00:02:30+00:00"},
        # Sent past the API (no reservation of this text) → unlogged_outbound.
        {"chat_tg_id": fx.TG_ANNA, "msg_id": 22, "author": "founder", "text": "Напишите мне",
         "sent_at": "2026-11-07T03:00:00+00:00"},
    ]
    resp = client.post("/crm/ingest/dm-messages", json={"items": items},
                       headers=fx.BOT)
    assert resp.status_code == 200 and resp.json()["inserted_or_ignored"] == 3, resp.text
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert row["state"] == "confirmed" and row["msg_ids"] == [20, 21]
    assert row["chat_tg_id"] == fx.TG_ANNA
    un = _q(pg, "select json_agg(row_to_json(u)) from crm_unlogged u")
    assert [(u["msg_id"], u["resolved_at"]) for u in un] == [(22, None)]
    kinds = _q(pg, "select json_agg(kind order by id) from crm_events "
                   f"where person_id = '{people['anna']}'")
    assert kinds == ["contact_reserved", "contact_confirmed", "unlogged_outbound"]
    # The same batch again changes nothing.
    client.post("/crm/ingest/dm-messages", json={"items": items},
                headers=fx.BOT)
    assert pg.value("select count(*) from crm_events where kind in "
                    "('contact_confirmed', 'unlogged_outbound')") == "2"
    # PATCH of the confirmed one: no change.
    assert _patch(eid, state="sent").json()["changed"] is False
    # /debts lists the unlogged message (ids only, no text).
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-07T04:00:00+00:00"))
    d = client.get(f"{_BASE}/debts?kinds=unlogged_outbound", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    assert d.json()["counts"]["unlogged_outbound"] == 1
    item = d.json()["items"][0]
    assert (item["kind"], item["person_id"], item["chat_tg_id"], item["msg_id"]) == (
        "unlogged_outbound", people["anna"], fx.TG_ANNA, 22)
    assert "Напишите" not in d.text
    # Flag off → the F2 /debts: the kind is unknown there (400), as before F4.
    monkeypatch.setattr(settings, "crm_contacts", False)
    crm_api._SNAPSHOT_CACHE.clear()
    d = client.get(f"{_BASE}/debts?kinds=unlogged_outbound", headers=_h(idem=None))
    assert d.status_code == 400
    d = client.get(f"{_BASE}/debts", headers=_h(idem=None))
    assert "unlogged_outbound" not in d.json()["counts"]


def test_reconcile_ignores_messages_before_enabling(people: dict[str, str], pg: PgCluster
                                                    ) -> None:
    pg.sql("update crm_policy set reconcile_since = '2026-11-07T00:00:00Z'")
    client.post("/crm/ingest/dm-messages", headers=fx.BOT,
                json={"items": [{"chat_tg_id": fx.TG_ANNA, "msg_id": 30, "author": "founder",
                                 "text": "старое", "sent_at": "2026-11-06T23:00:00+00:00"}]})
    assert pg.value("select count(*) from crm_unlogged") == "0"


def test_reply_debts_older_than_10_min_are_flagged(people: dict[str, str],
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T10:14:00+00:00"))
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=0", headers=_h(idem=None))
    anna = next(i for i in d.json()["items"] if i["person_id"] == people["anna"])
    assert anna["age_minutes"] == 9 and anna["alert"] is False
    crm_api._SNAPSHOT_CACHE.clear()
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T10:15:00+00:00"))
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=0", headers=_h(idem=None))
    anna = next(i for i in d.json()["items"] if i["person_id"] == people["anna"])
    assert anna["age_minutes"] == 10 and anna["alert"] is True


# ── inbound by e-mail / call ─────────────────────────────────────────────────

def test_inbound_email_opens_replies_in_its_channel_only(people: dict[str, str], pg: PgCluster,
                                                         clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    vera = people["vera"]
    body = {"direction": "inbound", "channel": "email", "ref": "<msg-1@mail.example>"}
    r = client.post(f"{_BASE}/persons/{vera}/contact-events", json=body, headers=_h())
    assert r.status_code == 201 and r.json()["direction"] == "inbound", r.text
    again = client.post(f"{_BASE}/persons/{vera}/contact-events", json=body, headers=_h())
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["contact_event_id"] == r.json()["contact_event_id"]
    ev = _q(pg, "select row_to_json(e) from crm_events e "
                f"where id = {r.json()['contact_event_id']}")
    assert ev["kind"] == "contact_inbound" and "msg-1" not in json.dumps(ev)
    # A reply by e-mail at 03:00 MSK passes; Telegram still knows nothing.
    r = _reserve(vera, channel="email")
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _code(_reserve(vera)) == "INBOUND_UNKNOWN"
    r = client.post(f"{_BASE}/persons/{vera}/contact-events",
                    json={"direction": "inbound", "channel": "founder_dm", "ref": "x"},
                    headers=_h())
    assert r.status_code == 400


# ── the bot outbox as touches ────────────────────────────────────────────────

def _outbox(pg: PgCluster, chat: int, recipient: str = "buyer") -> str:
    oid = str(uuid.uuid4())
    pg.sql("insert into crm_notify_outbox (id, event_type, recipient_key, chat_id, payload) "
           f"values ('{oid}', 'order_paid', '{recipient}', {chat}, '{{\"text\": \"x\"}}')")
    pg.sql(f"update crm_notify_outbox set status = 'claimed' where id = '{oid}'")
    pg.sql(f"update crm_notify_outbox set status = 'sent', sent_at = now() where id = '{oid}'")
    return oid


def test_outbox_touches_only_when_switched_on(people: dict[str, str], pg: PgCluster) -> None:
    _outbox(pg, fx.TG_ANNA)
    assert pg.value("select count(*) from crm_contact_permits") == "0"
    pg.sql("update crm_policy set outbox_touches = true")
    oid = _outbox(pg, fx.TG_ANNA)
    _outbox(pg, fx.TG_ANNA, recipient="founder")
    _outbox(pg, 99999)  # a chat of nobody: skipped, the worker's update stands
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert (row["person_id"], row["channel"], row["state"], row["rule"], row["source_key"]) == (
        people["anna"], "crm_bot", "sent", "outbox", f"outbox:{oid}")
    assert pg.value("select count(*) from crm_notify_outbox where status = 'sent'") == "4"
    # Sent again (a retry) → still one touch.
    pg.sql(f"update crm_notify_outbox set status = 'retry' where id = '{oid}'; "
           f"update crm_notify_outbox set status = 'sent' where id = '{oid}'")
    assert pg.value("select count(*) from crm_contact_permits") == "1"
    assert pg.value("select count(*) from crm_events where actor = 'outbox'") == "2"


def test_outbox_touch_never_breaks_the_worker(people: dict[str, str], pg: PgCluster) -> None:
    pg.sql("update crm_policy set outbox_touches = true")
    # A broken CRM side (the permits table locked down) must not fail «sent».
    pg.sql("alter table crm_contact_permits add constraint t_block check (rule <> 'outbox')")
    try:
        _outbox(pg, fx.TG_ANNA)
        assert pg.value("select count(*) from crm_notify_outbox where status = 'sent'") == "1"
        assert pg.value("select count(*) from crm_contact_permits") == "0"
    finally:
        pg.sql("alter table crm_contact_permits drop constraint t_block")


def test_model_lists_the_contact_rules(people: dict[str, str]) -> None:
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert m["contact"]["enabled"] is True and m["reply_alert_minutes"] == 10
    assert any("OUTSIDE_WINDOW" in row for row in m["contact"]["check_order"])
    assert "unlogged_outbound" in [k["kind"] for k in m["debt_kinds"]]


def _key_followup(pg: PgCluster, pid: str, at: str) -> None:
    """A sent follow-up of alpha's key to another person at ``at`` (UTC)."""
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, created_at, expires_at, sent_at) values "
           f"('{pid}', 'alpha', 'followup', 'followup', 'founder_dm', '{_sha(at)}', "
           f"'sent', '{at}', timestamptz '{at}' + interval '10 minutes', '{at}')")


def test_outside_window_next_allowed_is_the_latest_rule(people: dict[str, str], pg: PgCluster,
                                                        clock: Any) -> None:
    """19:00 MSK → OUTSIDE_WINDOW (the first rule refused), but the
    key's daily cap frees only at 12:00 MSK tomorrow: next_allowed_at is the
    max over every rule, not tomorrow's 10:00."""
    _anna_answered(pg)
    pg.sql("update crm_policy set key_followups_per_day = 1")
    _key_followup(pg, people["ira"], "2026-11-07T09:00:00+00:00")  # 12:00 MSK
    clock("2026-11-07T16:00:00+00:00")  # 19:00 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 422 and _code(r) == "OUTSIDE_WINDOW", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-08T09:00:00+00:00")
    # At that time it passes (the window is open, the cap freed).
    clock("2026-11-08T09:00:00+00:00")
    assert _reserve(people["anna"], purpose="followup").status_code == 201


def test_too_soon_next_allowed_covers_the_cap_too(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """TOO_SOON stays the code (TOO_SOON is checked first); its next_allowed_at is the
    later of «24 h after our turn» and «the key's cap frees», in the window."""
    _anna_answered(pg)  # our turn 2026-11-06 10:30 UTC
    pg.sql("update crm_policy set key_followups_per_day = 1")
    _key_followup(pg, people["ira"], "2026-11-07T08:30:00+00:00")
    clock("2026-11-07T09:00:00+00:00")  # 12:00 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    details = r.json()["error"]["details"]
    assert _at(details["next_allowed_at"]) == _at("2026-11-08T08:30:00+00:00")
    assert _at(details["last_outbound_at"]) == _at("2026-11-06T10:30:00+00:00")
    # Too soon alone: 24 h after our turn (inside the window) as before.
    pg.sql("update crm_policy set key_followups_per_day = 30")
    r = _reserve(people["anna"], purpose="followup")
    assert _code(r) == "TOO_SOON"
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-07T10:30:00+00:00")


def test_too_soon_ending_after_the_window_moves_to_the_next_opening(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """24 h after our turn falls at 19:30 MSK: the next opening, 10:00 tomorrow."""
    _anna_answered(pg, at="2026-11-06T16:30:00+00:00")  # 19:30 MSK
    clock("2026-11-07T09:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert _code(r) == "TOO_SOON", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-08T07:00:00+00:00")


def test_daily_cap_over_a_lowered_policy_waits_for_enough_slots(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Three follow-ups of the key today, the cap lowered to 2: a slot frees when
    the second oldest is 24 h old (the oldest alone leaves 2 = the cap)."""
    _anna_answered(pg)
    pg.sql("update crm_policy set key_followups_per_day = 2")
    for at in ("2026-11-07T07:00:00+00:00", "2026-11-07T08:00:00+00:00",
               "2026-11-07T08:30:00+00:00"):
        _key_followup(pg, people["ira"], at)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-08T08:00:00+00:00")


def test_model_reads_the_live_policy(people: dict[str, str], pg: PgCluster) -> None:
    """GET /model shows crm_policy as it is now, not the shipped defaults."""
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert m["windows"]["followup"] == {"timezone": "Europe/Moscow", "start": "10:00",
                                        "end": "18:00"}
    assert m["limits"]["followup_after_hours"] == 24
    pg.sql("update crm_policy set window_start = '11:00', window_end = '19:30', "
           "followup_after_hours = 48, max_turns_per_silence = 3, key_followups_per_day = 12, "
           "followup_cooldown_days = 3, reserve_minutes = 5")
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert m["windows"]["followup"] == {"timezone": "Europe/Moscow", "start": "11:00",
                                        "end": "19:30"}
    lim = m["limits"]
    assert (lim["followup_after_hours"], lim["followups_per_silence"],
            lim["key_followups_per_day"], lim["followup_cooldown_days"]) == (48, 2, 12, 3)
    assert m["contact"]["reserve_minutes"] == 5
    rows = m["contact"]["check_order"]
    assert any("48 h" in row and "TOO_SOON" in row for row in rows), rows
    assert any("11:00-19:30" in row and "OUTSIDE_WINDOW" in row for row in rows), rows
    assert any("12 follow-ups per key" in row for row in rows), rows
    assert any("cooldown (3 days)" in row for row in rows), rows


def _anna_debt(monkeypatch: pytest.MonkeyPatch, pid: str, now: str
               ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """The person's followup_due item (or None) and the followup_window of /debts at ``now``."""
    monkeypatch.setattr(crm_api, "_now", lambda: _at(now))
    crm_api._SNAPSHOT_CACHE.clear()
    d = client.get(f"{_BASE}/debts?kinds=followup_due", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    body = d.json()
    item = next((i for i in body["items"] if i["person_id"] == pid), None)
    return item, body["followup_window"]


def test_debts_followup_due_reads_the_live_policy(people: dict[str, str], pg: PgCluster,
                                                  clock: Any,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """/debts followup_due (the 24 h, the window, allowed_now, next_allowed_at)
    follows crm_policy as /model and the reservation do, not the shipped constants."""
    _anna_answered(pg)  # our answer 2026-11-06 10:30 UTC
    item, win = _anna_debt(monkeypatch, people["anna"], "2026-11-07T14:00:00+00:00")
    assert item is not None and item["allowed_now"] is True  # the shipped policy
    assert (win["start"], win["end"]) == ("10:00", "18:00")
    pg.sql("update crm_policy set window_start = '11:00', window_end = '19:30', "
           "followup_after_hours = 48")
    # 17:00 MSK, 27.5 h after our answer: not yet due under the 48 h rule.
    item, win = _anna_debt(monkeypatch, people["anna"], "2026-11-07T14:00:00+00:00")
    assert item is None
    assert (win["start"], win["end"]) == ("11:00", "19:30")
    # 19:00 MSK, 53.5 h: due, and the live window (to 19:30) is open.
    item, win = _anna_debt(monkeypatch, people["anna"], "2026-11-08T16:00:00+00:00")
    assert item is not None and item["allowed_now"] is True
    assert win["open_now"] is True and _at(win["closes_at"]) == _at("2026-11-08T16:30:00+00:00")
    clock("2026-11-08T16:00:00+00:00")
    assert _reserve(people["anna"], purpose="followup").status_code == 201  # the same verdict
    # 10:30 MSK: the shipped window is open, the live one (from 11:00) is not yet.
    item, win = _anna_debt(monkeypatch, people["anna"], "2026-11-09T07:30:00+00:00")
    assert item is not None and item["allowed_now"] is False
    assert _at(item["next_allowed_at"]) == _at("2026-11-09T08:00:00+00:00")
    assert win["open_now"] is False and _at(win["opens_at"]) == _at("2026-11-09T08:00:00+00:00")


def test_policy_row_matches_the_read_side_constants(people: dict[str, str],
                                                    pg: PgCluster) -> None:
    row = _q(pg, "select row_to_json(p) from crm_policy p")
    assert row["window_start"] == "10:00:00" and row["window_end"] == "18:00:00"
    assert (crm_api.WINDOW_START.isoformat(), crm_api.WINDOW_END.isoformat()) == (
        "10:00:00", "18:00:00")
    assert row["followup_after_hours"] == crm_api.FOLLOWUP_AFTER_HOURS
    assert row["max_turns_per_silence"] == crm_api.FOLLOWUPS_PER_SILENCE + 1
    assert row["timezone"] == "Europe/Moscow"
    assert row["followup_cooldown_days"] == 7


# ── rollback ────────────────────────────────────────────────────────────────


# ── regressions ─────────────────────────────────────────────────────────────

def test_repeated_evidence_never_reopens_a_reply(people: dict[str, str], pg: PgCluster,
                                                 clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    r = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 201
    # A live reservation without msg_ids: no evidence can be older than it.
    r2 = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=9)
    assert r2.status_code == 409 and _code(r2) == "INBOUND_NOT_NEW", r2.text
    assert _patch(r.json()["contact_event_id"], state="sent", chat_tg_id=TG_ZOYA,
                  msg_ids=[8]).status_code == 200
    clock("2026-11-07T00:05:00+00:00")
    # The same (or an older) id again is no evidence: our message 8 is newer.
    for seen in (7, 8):
        r3 = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=seen)
        assert r3.status_code == 409 and _code(r3) == "INBOUND_NOT_NEW", (seen, r3.text)
    # The person wrote again (9, after our 8) → a reply passes.
    r4 = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=9)
    assert r4.status_code == 201 and r4.json()["rule"] == "reply", r4.text


def test_bot_and_dm_answers_share_the_reply(people: dict[str, str], pg: PgCluster,
                                            clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    pid = people["anna"]
    # An automatic bot notification is not our answer: the reply stays open.
    pg.sql("update crm_policy set outbox_touches = true")
    _outbox(pg, fx.TG_ANNA)
    assert pg.value("select count(*) from crm_contact_permits where rule = 'outbox'") == "1"
    r = _reserve(pid, channel="crm_bot")
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    # The agent's bot answer is the Telegram answer: no second night reply in the DM.
    r = _reserve(pid)
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    assert r.json()["error"]["details"]["unfinished_contact_event_ids"] == [
        int(pg.value("select reserved_event_id from crm_contact_permits "
                     "where rule = 'reply'"))]


def test_expired_reservation_without_archive_stops_counting(people: dict[str, str],
                                                            clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    vera = people["vera"]
    client.post(f"{_BASE}/persons/{vera}/contact-events", headers=_h(),
                json={"direction": "inbound", "channel": "email", "ref": "m-1"})
    clock("2026-11-07T00:01:00+00:00")
    assert _reserve(vera, channel="email").status_code == 201
    assert _code(_reserve(vera, channel="email")) == "TOO_SOON"
    clock("2026-11-07T00:12:00+00:00")
    r = _reserve(vera, channel="email")
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_initiative_right_after_an_ack_is_capped(people: dict[str, str], pg: PgCluster,
                                                 clock: Any) -> None:
    """No second turn to a person within a day, even after «спасибо»."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Ок, спасибо", "2026-11-06T10:31:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T10:31:00+00:00")
    clock("2026-11-06T10:35:00+00:00")  # 13:35 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    details = r.json()["error"]["details"]
    assert details["scope"] == "person"
    assert _at(details["next_allowed_at"]) == _at("2026-11-07T10:30:00+00:00")


def test_patch_only_by_the_reserving_key(people: dict[str, str], pg: PgCluster,
                                         clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('other', '{_sha('crmkey_other')}', array['crm:read', 'crm:contact'])")
    crm_keys._LOOKUP_CACHE.clear()
    r = _patch(eid, key="crmkey_other", state="failed")
    assert r.status_code == 404 and _code(r) == "CONTACT_EVENT_NOT_FOUND"
    assert _patch(eid, key=_OWNER, state="failed").json()["state"] == "failed"


def test_late_patch_keeps_the_turn_inside_the_ttl(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """A late report without the archive: the turn is the reservation's time
    (never the PATCH time, never past a newer inbound)."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    clock("2026-11-07T02:00:00+00:00")
    r = _patch(eid, state="sent")
    assert r.status_code == 200 and _at(r.json()["sent_at"]) == _at("2026-11-07T00:00:00+00:00")


def test_window_closes_at_18_msk(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T14:59:59+00:00")  # 17:59:59 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and _at(r.json()["expires_at"]) == _at("2026-11-07T15:00:00+00:00")
    pg.sql("truncate crm_contact_permits cascade")
    clock("2026-11-07T15:00:00+00:00")  # 18:00 MSK
    assert _code(_reserve(people["anna"], purpose="followup")) == "OUTSIDE_WINDOW"


# ── regressions, part 1 ─────────────────────────────────────

def test_fix1_late_patch_never_lands_after_a_newer_inbound(people: dict[str, str],
                                                           pg: PgCluster, clock: Any) -> None:
    """Sent at 00:01, the person answered at 00:03, PATCH at 00:05 – her
    new message is owed an answer at once (not TOO_SOON until tomorrow)."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    _lead_wrote(pg, 5, "А рассрочка есть?", "2026-11-07T00:03:00+00:00")
    clock("2026-11-07T00:05:00+00:00")
    r = _patch(eid, state="sent")
    assert r.status_code == 200
    assert _at(r.json()["sent_at"]) <= _at("2026-11-07T00:03:00+00:00"), r.text
    clock("2026-11-07T00:06:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("рассрочка"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_fix1_reconcile_takes_the_archived_time(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    """PATCH first (no ids), the archive later: the archived send time wins."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    clock("2026-11-07T00:05:00+00:00")
    assert _patch(eid, state="sent").status_code == 200
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 4, "author": "founder", "text": "hi",
                "sent_at": "2026-11-07T00:01:00+00:00"},
               {"chat_tg_id": fx.TG_ANNA, "msg_id": 5, "author": "lead", "text": "А ещё?",
                "sent_at": "2026-11-07T00:03:00+00:00"}])
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert row["state"] == "confirmed" and row["msg_ids"] == [4]
    assert _at(row["sent_at"]) == _at("2026-11-07T00:01:00+00:00")
    clock("2026-11-07T00:20:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("ещё"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_fix1_reconcile_by_msg_id_takes_the_archived_time(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    """PATCH with a not-yet-archived msg_id, the archive confirms it later."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    clock("2026-11-07T00:05:00+00:00")
    assert _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[4]).status_code == 200
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 4, "author": "founder", "text": "hi",
                "sent_at": "2026-11-07T00:01:00+00:00"},
               {"chat_tg_id": fx.TG_ANNA, "msg_id": 5, "author": "lead", "text": "А ещё?",
                "sent_at": "2026-11-07T00:02:00+00:00"}])
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert row["state"] == "confirmed"
    assert _at(row["sent_at"]) == _at("2026-11-07T00:01:00+00:00")
    clock("2026-11-07T00:20:00+00:00")
    assert _reserve(people["anna"], text_sha256=_sha("ещё")).status_code == 201


def test_fix2_patch_msg_ids_only_new_and_unbound(people: dict[str, str], pg: PgCluster,
                                                clock: Any) -> None:
    """An old founder message, a message of the person or one another permit
    claimed is not this send: 422, the turn stays where it is."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    for ids in ([2], [3]):  # 2: ours of 05.11; 3: hers
        r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=ids)
        assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", (ids, r.text)
    assert pg.value("select state from crm_contact_permits") == "reserved"
    _dm(pg, fx.TG_ANNA, 11, "founder", "hi", "2026-11-07T00:01:00+00:00")
    assert _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[11]).status_code == 200
    # Another reservation cannot claim message 11 again (nor an unarchived one twice).
    r2 = _reserve(people["anna"], key=_OWNER, override=True, override_reason="тест",
                  text_sha256=_sha("2"))
    assert r2.status_code == 201
    r = _patch(r2.json()["contact_event_id"], key=_OWNER, state="sent", chat_tg_id=fx.TG_ANNA,
               msg_ids=[11])
    assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", r.text
    # No backward skew: a message archived a minute before the
    # reservation is not this send.
    _dm(pg, fx.TG_ANNA, 12, "founder", "Ещё", "2026-11-06T23:59:00+00:00")
    r = _patch(r2.json()["contact_event_id"], key=_OWNER, state="sent", chat_tg_id=fx.TG_ANNA,
               msg_ids=[12])
    assert r.status_code == 422 and r.json()["error"]["details"]["reason"] == "not_this_send"


def test_fix3_one_followup_after_a_closing_ack(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    """ONE follow-up to a person who went silent – after «спасибо»
    the turns restart, the follow-ups do not."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Спасибо", "2026-11-06T11:00:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T11:00:00+00:00")
    clock("2026-11-07T11:30:00+00:00")  # 14:30 MSK
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-08T12:00:00+00:00")  # 15:00 MSK, 24.5 h later
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text


def test_fix4_stale_ack_never_refuses_a_reply(people: dict[str, str], pg: PgCluster,
                                              clock: Any) -> None:
    """«спасибо» (needs_reply false), then a NEW question at 23:00 MSK and a
    note without needs_reply: the old flag is about the old message – reply."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Ок, спасибо", "2026-11-06T10:31:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T10:31:00+00:00")
    _lead_wrote(pg, 6, "А можно в рассрочку?", "2026-11-06T20:00:00+00:00")
    _note(fx.TG_ANNA, None)
    clock("2026-11-06T20:05:00+00:00")  # 23:05 MSK
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert r.json()["policy"]["owes_reply"] is True


def test_fix4_ack_of_the_latest_message_still_closes(people: dict[str, str], pg: PgCluster,
                                                     clock: Any) -> None:
    """The flag bound to the latest inbound keeps working."""
    _lead_wrote(pg, 5, "Спасибо", "2026-11-06T10:31:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T10:31:00+00:00")
    clock("2026-11-06T20:00:00+00:00")
    assert _code(_reserve(people["anna"])) == "OUTSIDE_WINDOW"
    # A note with no last_lead_msg_at binds to nothing (never to the
    # stored dialog stamp) – the newest message is owed a reply.
    _lead_wrote(pg, 6, "Спасибо ещё раз", "2026-11-06T20:01:00+00:00")
    clock("2026-11-06T20:02:00+00:00")
    assert _reserve(people["anna"], text_sha256=_sha("3")).status_code == 201
    pg.sql("truncate crm_contact_permits cascade")
    _note(fx.TG_ANNA, False)
    assert _reserve(people["anna"], text_sha256=_sha("4")).json()["rule"] == "reply"
    pg.sql("truncate crm_contact_permits cascade")
    _note(fx.TG_ANNA, False, "2026-11-06T20:01:00+00:00")
    assert _code(_reserve(people["anna"], text_sha256=_sha("5"))) == "OUTSIDE_WINDOW"


def test_fix5_outbox_trigger_never_waits_for_a_lock(people: dict[str, str],
                                                    pg: PgCluster) -> None:
    """The policy row locked (an upgrade, an admin) → the worker's «sent»
    still lands at once, switch on or off; its lock_timeout is left as it was."""
    oid = str(uuid.uuid4())
    pg.sql("insert into crm_notify_outbox (id, event_type, recipient_key, chat_id, payload) "
           f"values ('{oid}', 'order_paid', 'buyer', {fx.TG_ANNA}, '{{}}'); "
           f"update crm_notify_outbox set status = 'claimed' where id = '{oid}'")
    out: dict[str, Any] = {}

    def holder() -> None:
        out["h"] = pg.sql("begin; lock table crm_policy in access exclusive mode; "
                          "select pg_sleep(2.5); commit;", check=False)

    for switch in ("false", "true"):
        pg.sql(f"update crm_policy set outbox_touches = {switch}; "
               f"update crm_notify_outbox set status = 'claimed' where id = '{oid}'")
        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.5)
        started = time.monotonic()
        r = pg.sql("begin; set local lock_timeout = '7s'; "
                   f"update crm_notify_outbox set status = 'sent', sent_at = now() "
                   f"where id = '{oid}'; show lock_timeout; commit;", check=False)
        waited = time.monotonic() - started
        t.join()
        assert r.returncode == 0, r.stderr
        assert waited < 1.5, (switch, waited)
        assert "7s" in r.stdout.split(), r.stdout
    assert pg.value(f"select status from crm_notify_outbox where id = '{oid}'") == "sent"


def test_fix6_key_daily_cap_holds_under_parallel_reserves(people: dict[str, str],
                                                          pg: PgCluster, clock: Any) -> None:
    """Two persons, one key, cap 1: the second reservation waits for the
    first and is refused (the person locks alone would let both pass)."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pg.sql("update crm_policy set key_followups_per_day = 1")
    facts = json.dumps({"tg_last_inbound_at": "2026-11-05T10:00:00+00:00", "tg_owes": False,
                        "coverage": "known", "status": "open"})
    ctx = json.dumps({"actor": "alpha", "actor_kind": "agent", "key_name": "alpha",
                      "now": "2026-11-07T11:00:00+00:00"})
    req = json.dumps({"channel": "founder_dm", "purpose": "followup", "text_sha256": _sha("i")})
    out: dict[str, Any] = {}

    def holder() -> None:
        out["a"] = pg.sql(f"begin; select crm_reserve_contact('{people['vera']}', '{req}', "
                          f"'{facts}', '{ctx}'); select pg_sleep(1.5); commit;", check=False)

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.5)
    r = _reserve(people["anna"], purpose="followup")
    t.join()
    assert out["a"].returncode == 0 and '"rule": "followup"' in out["a"].stdout, out["a"].stdout
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    assert pg.value("select count(*) from crm_contact_permits where rule = 'followup'") == "1"


def _unlogged(pg: PgCluster, pid: str, n: int, at: str, start: int = 100) -> None:
    pg.sql("insert into crm_unlogged (person_id, chat_tg_id, msg_id, sent_at) "
           f"select '{pid}', {fx.TG_ANNA}, g, '{at}'::timestamptz + (g / 3) * interval '1 second' "
           f"from generate_series({start}, {start + n - 1}) g")


def _debts_pages(limit: int, kinds: str = "unlogged_outbound") -> tuple[list[Any], dict[str, Any]]:
    seen: list[Any] = []
    cursor = None
    first: dict[str, Any] = {}
    while True:
        q = f"{_BASE}/debts?kinds={kinds}&limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        d = client.get(q, headers=_h(idem=None))
        assert d.status_code == 200, d.text
        first = first or d.json()
        seen += [(i["kind"], i.get("msg_id")) for i in d.json()["items"]]
        cursor = d.json()["next_cursor"]
        if not cursor:
            return seen, first


def test_fix7_unlogged_pages_never_skip_ties(people: dict[str, str], pg: PgCluster,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Three messages of one person in the same second, one per page."""
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-07T04:00:00+00:00"))
    _unlogged(pg, people["anna"], 6, "2026-11-07T03:00:00+00:00", start=102)
    seen, _ = _debts_pages(1)
    assert [m for _, m in seen] == list(range(102, 108)), seen


def test_fix8_unlogged_beyond_500_are_all_listed(people: dict[str, str], pg: PgCluster,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """The cursor is applied in SQL (keyset), the count is the real one."""
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-07T04:00:00+00:00"))
    _unlogged(pg, people["anna"], 520, "2026-11-07T03:00:00+00:00")
    seen, first = _debts_pages(200, kinds="unlogged_outbound,reply")
    msgs = [m for k, m in seen if k == "unlogged_outbound"]
    assert msgs == list(range(100, 620)) and first["counts"]["unlogged_outbound"] == 520
    assert [k for k, _ in seen][0] == "reply"  # rank order across kinds kept


def test_flag_off_debts_and_model_are_the_read_only_ones(people: dict[str, str],
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """CRM_CONTACTS off – no new keys, unlogged_outbound unknown (400)."""
    monkeypatch.setattr(settings, "crm_contacts", False)
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T10:15:00+00:00"))
    d = client.get(f"{_BASE}/debts?reply_older_than_min=0", headers=_h(idem=None))
    assert d.status_code == 200 and d.json()["items"], d.text
    for item in d.json()["items"]:
        assert not {"alert", "chat_tg_id", "msg_id", "sent_at"} & set(item), item
    assert "unlogged_outbound" not in d.json()["counts"]
    r = client.get(f"{_BASE}/debts?kinds=unlogged_outbound", headers=_h(idem=None))
    assert r.status_code == 400, r.text
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert "contact" not in m and "reply_alert_minutes" not in m
    assert [k["kind"] for k in m["debt_kinds"]] == ["reply", "followup_due",
                                                     "postpone_expired", "blind_spot"]


def test_fix10_evidence_never_archived_is_flagged(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """Seen_inbound_msg_id 9 never shows up in the archive read past the
    reconciliation window → an evidence_mismatch event; one that does → none."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_inbound_msg_id=9)
    assert r.status_code == 201, r.text
    pid = r.json()["permit_id"]
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 10, "author": "lead", "text": "Алло",
                "sent_at": "2026-11-07T00:10:00+00:00"}])
    assert pg.value("select count(*) from crm_events where kind = 'evidence_mismatch'") == "0"
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 11, "author": "lead", "text": "Алло?",
                "sent_at": "2026-11-07T00:30:00+00:00"}])
    ev = _q(pg, "select row_to_json(e) from crm_events e where kind = 'evidence_mismatch'")
    assert ev["payload"]["permit_id"] == pid and ev["ref_msg_id"] == 9
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 12, "author": "lead", "text": "Ау",
                "sent_at": "2026-11-07T00:40:00+00:00"}])
    assert pg.value("select count(*) from crm_events where kind = 'evidence_mismatch'") == "1"
    # The evidence archived (late) → nothing to flag.
    pg.sql("truncate crm_contact_permits cascade")
    clock("2026-11-07T01:00:00+00:00")
    r = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_inbound_msg_id=13,
                 text_sha256=_sha("2"))
    assert r.status_code == 201, r.text
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 13, "author": "lead", "text": "Да",
                "sent_at": "2026-11-07T00:59:30+00:00"},
               {"chat_tg_id": fx.TG_ANNA, "msg_id": 14, "author": "lead", "text": "Жду",
                "sent_at": "2026-11-07T01:40:00+00:00"}])
    assert pg.value("select count(*) from crm_events where kind = 'evidence_mismatch'") == "1"


def test_fix11_archived_unanswered_inbound_is_known(people: dict[str, str], pg: PgCluster,
                                                    clock: Any) -> None:
    """A chat not fully archived (coverage unknown), but the archive holds
    her unanswered message: the server knows she wrote – a reply, not
    INBOUND_UNKNOWN."""
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    card = client.get(f"{_BASE}/persons/{zoya}", headers=_h(idem=None)).json()
    assert card["reply_debt"]["coverage"] == "unknown" and card["reply_debt"]["owes_reply"]
    r = _reserve(zoya)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


# ── regressions, part 2 ─────────────────────────────────────

def _night_question(pg: PgCluster) -> None:
    """Our message at 23:59 MSK (archived), her question at 00:00 MSK."""
    _anna_answered(pg, "2026-11-06T20:59:00+00:00")
    _lead_wrote(pg, 5, "А рассрочка есть?", "2026-11-06T21:00:00+00:00")


def test_old_message_never_reopens_a_night_reply(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    """PATCH claims our 23:59 message for a reservation of 00:01 (inside
    the old 2-minute skew) – 422; the turn stays at the reservation, a second
    «reply» at night is refused."""
    _night_question(pg)
    clock("2026-11-06T21:01:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    eid = r.json()["contact_event_id"]
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[4])
    assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", r.text
    assert r.json()["error"]["details"]["reason"] == "not_this_send"
    r = _patch(eid, state="sent")
    assert r.status_code == 200 and _at(r.json()["sent_at"]) == _at("2026-11-06T21:01:00+00:00")
    clock("2026-11-06T21:05:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text


def test_reconcile_never_confirms_an_old_claim(people: dict[str, str],
                                                       pg: PgCluster, clock: Any) -> None:
    """The claimed id is archived only later and is older than the
    reservation (or her inbound): not confirmed, the turn stays where it was."""
    _lead_wrote(pg, 5, "А рассрочка есть?", "2026-11-06T21:00:00+00:00")
    clock("2026-11-06T21:01:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    assert _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[4]).status_code == 200
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 4, "author": "founder", "text": "hi",
                "sent_at": "2026-11-06T20:59:30+00:00"}])
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert row["state"] == "sent", row
    assert _at(row["sent_at"]) == _at("2026-11-06T21:01:00+00:00")
    clock("2026-11-06T21:05:00+00:00")
    assert _code(_reserve(people["anna"], text_sha256=_sha("2"))) == "TOO_SOON"


def test_claimed_text_must_be_the_reserved_one(people: dict[str, str],
                                                       pg: PgCluster, clock: Any) -> None:
    """An archived message of this send's time but another text is not
    this send (422 text_mismatch); the reserved text is."""
    _lead_wrote(pg, 5, "А рассрочка есть?", "2026-11-06T21:00:00+00:00")
    clock("2026-11-06T21:01:00+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    _dm(pg, fx.TG_ANNA, 6, "founder", "Совсем другое", "2026-11-06T21:01:20+00:00")
    _dm(pg, fx.TG_ANNA, 7, "founder", "  hi ", "2026-11-06T21:01:30+00:00")
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[6])
    assert r.status_code == 422 and r.json()["error"]["details"]["reason"] == "text_mismatch"
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[7])
    assert r.status_code == 200 and r.json()["state"] == "confirmed", r.text
    assert _at(r.json()["sent_at"]) == _at("2026-11-06T21:01:30+00:00")


def test_same_second_as_the_reservation_is_this_send(people: dict[str, str],
                                                             pg: PgCluster, clock: Any) -> None:
    """Telegram dates are whole seconds: a message of the reservation's second
    is this send; its turn is never earlier than the reservation."""
    clock("2026-11-07T00:00:00.700000+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    _dm(pg, fx.TG_ANNA, 6, "founder", "hi", "2026-11-07T00:00:00+00:00")
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[6])
    assert r.status_code == 200 and r.json()["state"] == "confirmed", r.text
    assert _at(r.json()["sent_at"]) == _at("2026-11-07T00:00:00.700000+00:00")


def test_unlogged_followup_after_an_ack_is_the_followup(people: dict[str, str],
                                                                pg: PgCluster,
                                                                clock: Any) -> None:
    """After «спасибо» a follow-up went out past the API (archived, no
    permit): it IS the one follow-up – no second one a day later."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Спасибо", "2026-11-06T11:00:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T11:00:00+00:00")
    _dm(pg, fx.TG_ANNA, 6, "founder", "Напоминаю о себе", "2026-11-07T11:00:00+00:00")
    clock("2026-11-08T12:00:00+00:00")  # 15:00 MSK, 25 h later
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    assert r.json()["error"]["details"]["followups_since_inbound"] == 1


def test_late_note_never_binds_to_a_newer_question(people: dict[str, str],
                                                           pg: PgCluster, clock: Any) -> None:
    """«ок», then a new question; the AI note about the «ок» arrives late
    with no last_lead_msg_at – unbound, the question is owed a reply at night."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Ок", "2026-11-06T11:00:00+00:00")
    _lead_wrote(pg, 6, "А можно в рассрочку?", "2026-11-06T20:00:00+00:00")
    _note(fx.TG_ANNA, False)
    assert pg.value("select count(*) from crm_applications "
                    "where ai_needs_reply_inbound_at is not null") == "0"
    clock("2026-11-06T20:05:00+00:00")  # 23:05 MSK
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_same_second_ack_and_question_owe_a_reply(people: dict[str, str],
                                                          pg: PgCluster, clock: Any) -> None:
    """«ок» and a new question in the same second, the note bound by time
    only – ambiguous, a reply is owed; bound by the message id – exact."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Ок", "2026-11-06T20:00:00+00:00")
    _lead_wrote(pg, 6, "А рассрочка?", "2026-11-06T20:00:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T20:00:00+00:00")
    clock("2026-11-06T20:05:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    pg.sql("truncate crm_contact_permits cascade")
    # Bound to the «ок» (5), not the latest message (6): a reply.
    _note(fx.TG_ANNA, False, "2026-11-06T20:00:00+00:00", last_lead_msg_id=5)
    assert _reserve(people["anna"], text_sha256=_sha("2")).status_code == 201
    pg.sql("truncate crm_contact_permits cascade")
    # Bound to the latest message by its id: it needs no answer.
    _note(fx.TG_ANNA, False, "2026-11-06T20:00:00+00:00", last_lead_msg_id=6)
    assert _code(_reserve(people["anna"], text_sha256=_sha("3"))) == "OUTSIDE_WINDOW"


def test_one_followup_a_week_through_acks(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """Follow-up → «ок» → follow-up … is capped: one follow-up a week
    unless she wrote something that needs an answer since."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _lead_wrote(pg, 5, "Ок", "2026-11-07T11:30:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-07T11:30:00+00:00")
    clock("2026-11-08T12:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    assert _at(r.json()["error"]["details"]["next_allowed_at"]) == _at("2026-11-14T11:00:00+00:00")
    pg.sql("update crm_policy set followup_cooldown_days = 1")
    assert _reserve(people["anna"], purpose="followup", text_sha256=_sha("3")).status_code == 201


def test_a_real_question_resets_the_week(people: dict[str, str], pg: PgCluster,
                                                 clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _lead_wrote(pg, 5, "А когда старт?", "2026-11-07T11:30:00+00:00")
    _note(fx.TG_ANNA, True, "2026-11-07T11:30:00+00:00")
    clock("2026-11-07T11:35:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("2"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-08T12:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("3"))
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text


def test_unknown_coverage_unlocks_only_the_reply(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    """The archive proves her unanswered message in a chat not fully
    archived – a reply passes, an initiative is still INBOUND_UNKNOWN."""
    clock("2026-11-07T11:00:00+00:00")  # 14:00 MSK
    zoya = _zoya(pg)
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-05T20:00:00+00:00")
    for purpose in ("followup", "first_touch"):
        r = _reserve(zoya, purpose=purpose)
        assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", (purpose, r.text)
    assert _reserve(zoya).json()["rule"] == "reply"


def test_debts_watcher_flag_uses_the_binding(people: dict[str, str], pg: PgCluster,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """/debts «watcher_says_no_reply» trusts only a verdict bound to the
    latest inbound (flag on); flag off it is the ai_updated_at rule."""
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T21:00:00+00:00"))
    _lead_wrote(pg, 5, "Ок", "2026-11-06T11:00:00+00:00")
    _lead_wrote(pg, 6, "А рассрочка?", "2026-11-06T20:00:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T11:00:00+00:00")

    def anna_flag() -> bool:
        crm_api._SNAPSHOT_CACHE.clear()
        d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=0", headers=_h(idem=None))
        assert d.status_code == 200, d.text
        return next(i for i in d.json()["items"]
                    if i["person_id"] == people["anna"])["watcher_says_no_reply"]

    assert anna_flag() is False
    card = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None)).json()
    assert card["reply_debt"]["watcher_says_no_reply"] is False
    _note(fx.TG_ANNA, False, "2026-11-06T20:00:00+00:00")
    assert anna_flag() is True
    # Bound to the old «ок» again; flag off reads ai_updated_at (a note after
    # the inbound says no answer is needed).
    _note(fx.TG_ANNA, False, "2026-11-06T11:00:00+00:00")
    assert anna_flag() is False
    monkeypatch.setattr(settings, "crm_contacts", False)
    assert anna_flag() is True


def test_out_of_range_cursor_is_400(people: dict[str, str]) -> None:
    """A forged unlogged cursor far in the future → 400 BAD_CURSOR, not 500."""
    raw = json.dumps({"s": "debts", "k": 4, "v": 1e15, "p": "", "t": 1}).encode()
    cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    d = client.get(f"{_BASE}/debts?kinds=unlogged_outbound&cursor={cursor}",
                   headers=_h(idem=None))
    assert d.status_code == 400 and d.json()["error"]["code"] == "BAD_CURSOR", d.text


def test_unbound_ok_never_resets_the_week(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    """An «ок» the AI verdict is not bound to (a note
    without last_lead_msg_at) is owed a reply, but it is no proof the person
    needs one – the cooldown still holds the next follow-up."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _lead_wrote(pg, 5, "Ок", "2026-11-07T11:30:00+00:00")
    _note(fx.TG_ANNA, False)
    clock("2026-11-07T20:00:00+00:00")  # 23:00 MSK: she wrote last – a reply passes
    r = _reserve(people["anna"], text_sha256=_sha("2"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-09T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("3"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    assert "next_allowed_at" in r.json()["error"]["details"]


def test_two_part_send_is_not_hash_checked(people: dict[str, str], pg: PgCluster,
                                                   clock: Any) -> None:
    """A 2-part reservation's hash need not be one part's: its claimed part is
    checked by time only."""
    clock("2026-11-07T00:00:00+00:00")
    eid = _reserve(people["anna"], parts=2).json()["contact_event_id"]
    _dm(pg, fx.TG_ANNA, 6, "founder", "Часть первая", "2026-11-07T00:00:30+00:00")
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[6])
    assert r.status_code == 200 and r.json()["state"] == "confirmed", r.text


def test_msg_id_binding_needs_no_same_second_other_chat() -> None:
    """``bound_verdict`` by msg_id: the newest message of another chat in the
    same second makes the binding ambiguous; one chat is exact."""
    at = "2026-11-06T20:00:00+00:00"
    app_row = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_msg_id": 6}
    one_chat = [{"chat_tg_id": 1, "msg_id": 6, "sent_at": at},
                {"chat_tg_id": 1, "msg_id": 5, "sent_at": at}]
    two_chats = [{"chat_tg_id": 1, "msg_id": 6, "sent_at": at},
                 {"chat_tg_id": 2, "msg_id": 3, "sent_at": at}]
    assert crm_api.bound_verdict([app_row], _at(at), one_chat) is False
    assert crm_api.bound_verdict([app_row], _at(at), two_chats) is None
    # By time only, two messages in that second are ambiguous.
    by_time = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_at": at}
    assert crm_api.bound_verdict([by_time], _at(at), one_chat) is None
    assert crm_api.bound_verdict([by_time], _at(at), one_chat[:1]) is False
    assert crm_api.bound_verdict([by_time, {**by_time, "ai_needs_reply": True}],
                                     _at(at), one_chat[:1]) is True


# ── The archive order is msg_id order, the cooldown reads the archive ──

def _debt_kinds(pid: str) -> set[str]:
    crm_api._SNAPSHOT_CACHE.clear()
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=0", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    return {i["kind"] for i in d.json()["items"] if i["person_id"] == pid}


def test_a_same_second_question_after_ours_is_owed(people: dict[str, str],
                                                         pg: PgCluster, clock: Any,
                                                         monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
    """Our message 100 and her question 101 share a second – msg_id
    order says she wrote last: the card, /debts and a reply at 23:05 MSK."""
    at = "2026-11-06T20:00:00+00:00"
    _dm(pg, fx.TG_ANNA, 100, "founder", "Стоимость – на сайте", at)
    pg.sql(f"update crm_applications set last_founder_msg_at = '{at}', "
           f"last_sender = 'founder' where id = '{fx.APP_ANNA}'")
    _lead_wrote(pg, 101, "А рассрочка есть?", at)
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T20:05:00+00:00"))
    card = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None)).json()
    assert card["reply_debt"]["owes_reply"] is True, card["reply_debt"]
    assert card["reply_debt"]["unanswered_inbound"] == 1
    assert _debt_kinds(people["anna"]) == {"reply"}
    clock("2026-11-06T20:05:00+00:00")  # 23:05 MSK
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert r.json()["policy"]["channel_turns_since_inbound"] == 0


def test_a_same_second_ours_after_her_is_our_turn(people: dict[str, str],
                                                        pg: PgCluster, clock: Any) -> None:
    """The mirror of A: her 100, our answer 101 in the same second – answered,
    no second message at night."""
    at = "2026-11-06T20:00:00+00:00"
    _lead_wrote(pg, 100, "А рассрочка есть?", at)
    _dm(pg, fx.TG_ANNA, 101, "founder", "Есть", at)
    pg.sql(f"update crm_applications set last_founder_msg_at = '{at}', "
           f"last_sender = 'founder' where id = '{fx.APP_ANNA}'")
    card = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None)).json()
    assert card["reply_debt"]["owes_reply"] is False, card["reply_debt"]
    clock("2026-11-06T20:05:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    assert r.json()["error"]["details"]["last_outbound_at"].startswith("2026-11-06T20:00:00")


def test_b_unlogged_followup_after_an_ack_holds_the_week(people: dict[str, str],
                                                               pg: PgCluster,
                                                               clock: Any) -> None:
    """«спасибо» (bound) → our follow-up sent past the API (archived,
    unlogged) → «ок» (bound) → a follow-up 25 h later is the SECOND one inside
    the week: FOLLOWUP_LIMIT (the archive, not the permits, says so)."""
    _anna_answered(pg)
    _lead_wrote(pg, 5, "Спасибо", "2026-11-06T11:00:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-06T11:00:00+00:00")
    _dm(pg, fx.TG_ANNA, 6, "founder", "Напоминаю о себе", "2026-11-07T11:00:00+00:00")
    _lead_wrote(pg, 7, "Ок", "2026-11-07T11:30:00+00:00")
    _note(fx.TG_ANNA, False, "2026-11-07T11:30:00+00:00")
    clock("2026-11-08T12:00:00+00:00")  # 15:00 MSK, 25 h after our follow-up
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    details = r.json()["error"]["details"]
    assert _at(details["last_followup_at"]) == _at("2026-11-07T11:00:00+00:00")
    # A manual reply to a real question is no follow-up: the week does not start.
    pg.sql("truncate crm_contact_permits cascade; delete from crm_dm_messages "
           f"where chat_tg_id = {fx.TG_ANNA} and msg_id in (5, 6, 7)")
    _lead_wrote(pg, 5, "А когда старт?", "2026-11-06T11:00:00+00:00")
    _note(fx.TG_ANNA, True, "2026-11-06T11:00:00+00:00")
    _dm(pg, fx.TG_ANNA, 6, "founder", "15 ноября", "2026-11-06T11:05:00+00:00")
    clock("2026-11-07T12:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("3"))
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text


def test_tie_across_bot_and_dm_is_owed(people: dict[str, str], pg: PgCluster,
                                             clock: Any) -> None:
    """Our bot follow-up and her DM message in the same second (two chats: no
    msg_id order between them) – she wrote last: a reply at 23:00 MSK."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00.300000+00:00")
    r = _reserve(people["anna"], channel="crm_bot", purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _lead_wrote(pg, 5, "А можно подробнее?", "2026-11-07T11:00:00+00:00")
    clock("2026-11-07T20:00:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("2"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_stamp_of_an_unarchived_message_is_a_turn(people: dict[str, str],
                                                        pg: PgCluster, clock: Any) -> None:
    """The watcher saw our message the archive has not got yet (the shared cast:
    11-06 09:00 after our answer 2): a second turn of that silence – a follow-up,
    the week holds; her question after it is still owed a reply at night."""
    pg.sql("update crm_applications set last_founder_msg_at = '2026-11-06T09:00:00+00:00' "
           f"where id = '{fx.APP_ANNA}'")
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-08T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup", text_sha256=_sha("2"))
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    assert _at(r.json()["error"]["details"]["last_followup_at"]) == _at("2026-11-06T09:00:00+00:00")


def test_archive_order_primitives() -> None:
    """``_after``: one chat – msg_id order inside a second; two chats in one
    second – unordered, so the person's message there stays unanswered."""
    at = "2026-11-06T20:00:00+00:00"
    ours = {"chat_tg_id": 1, "msg_id": 100, "author": "founder", "sent_at": at}
    hers = {"chat_tg_id": 1, "msg_id": 101, "author": "lead", "sent_at": at}
    elsewhere = {"chat_tg_id": 2, "msg_id": 7, "author": "lead", "sent_at": at}
    assert crm_api._after(hers, ours) and not crm_api._after(ours, hers)
    assert not crm_api._after(ours, elsewhere) and not crm_api._after(elsewhere, ours)
    assert crm_api._unanswered([hers, elsewhere], [ours], _at(at)) == [hers, elsewhere]
    answer = {**ours, "msg_id": 102}
    assert crm_api._unanswered([hers, elsewhere], [answer], _at(at)) == [elsewhere]


def test_old_channel_inbound_is_read(people: dict[str, str], clock: Any) -> None:
    """Her e-mail answered, then a call answered, both older
    than the week – the e-mail inbound is still read: no night «reply» by
    e-mail (the scan starts no later than this channel's latest inbound)."""
    vera = people["vera"]
    for at, channel, ref in (("2026-10-01T09:00:00+00:00", "email", "m-1"),
                             ("2026-10-11T09:00:00+00:00", "call", "c-1")):
        clock(at)
        r = client.post(f"{_BASE}/persons/{vera}/contact-events", headers=_h(),
                        json={"direction": "inbound", "channel": channel, "ref": ref})
        assert r.status_code == 201, r.text
        clock(at.replace("09:00", "09:30"))
        r = _reserve(vera, channel=channel, text_sha256=_sha(ref))
        assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
        assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-10-31T00:00:00+00:00")  # 03:00 MSK
    r = _reserve(vera, channel="email", text_sha256=_sha("again"))
    assert r.status_code == 422 and _code(r) == "OUTSIDE_WINDOW", r.text


def test_same_second_answer_is_claimed_and_ordered(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    """Her 10, our answer 11 and her 12 in one second – the
    claim of 11 is this send (its second is the inbound's), the archive orders
    the rest: she wrote last, a reply at 23:00 MSK passes."""
    at = "2026-11-06T20:00:00+00:00"
    _lead_wrote(pg, 10, "Есть рассрочка?", at)
    clock("2026-11-06T20:00:00.400000+00:00")
    eid = _reserve(people["anna"]).json()["contact_event_id"]
    _dm(pg, fx.TG_ANNA, 11, "founder", "hi", at)
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[11])
    assert r.status_code == 200 and r.json()["state"] == "confirmed", r.text
    _lead_wrote(pg, 12, "А на сколько месяцев?", at)
    clock("2026-11-06T20:05:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("2"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


# ── A full same-second read is no proof the second is complete ──

def _overflow_tie(pg: PgCluster, people: dict[str, str]) -> None:
    """Anna and Boris merged (one person, two chats). In one second Anna's chat
    holds _SAME_SECOND messages, the newest an «ок» the AI bound by msg_id;
    Boris's chat a question with a lower msg_id – the 21st in archive order, so
    a read capped at _SAME_SECOND never sees it."""
    out = pg.value(f"select crm_person_merge('{people['anna']}', '{people['boris']}', "
                   "'test', 'tester')")
    assert json.loads(out)["status"] == "merged", out
    _anna_answered(pg)
    at = "2026-11-06T20:00:00+00:00"
    _lead_wrote(pg, 1, "А рассрочка есть?", at, chat=fx.TG_BORIS)
    cap = crm_api._SAME_SECOND
    for i in range(cap):
        _lead_wrote(pg, 10 + i, "Ок" if i == cap - 1 else f"Часть {i}", at)
    _note(fx.TG_ANNA, False, at, last_lead_msg_id=10 + cap - 1)


def test_overflow_tie_reply_is_not_refused(people: dict[str, str], pg: PgCluster,
                                              clock: Any) -> None:
    """The anti-spam verdict (``_latest_inbound_facts``): the «ок» is not proven the
    latest message – a reply to Boris's question passes at 23:05 MSK."""
    _overflow_tie(pg, people)
    clock("2026-11-06T20:05:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text


def test_overflow_tie_card_owes_a_reply(people: dict[str, str], pg: PgCluster) -> None:
    """The card's reply debt: the watcher's «ок» does not hide the question."""
    _overflow_tie(pg, people)
    card = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None))
    assert card.status_code == 200, card.text
    debt = card.json()["reply_debt"]
    assert (debt["owes_reply"], debt["watcher_says_no_reply"]) == (True, False), debt


def test_overflow_tie_debts_snapshot_owes_a_reply(people: dict[str, str], pg: PgCluster,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """The /debts snapshot (``_snap_person``): the same – no «watcher says no reply»."""
    _overflow_tie(pg, people)
    monkeypatch.setattr(crm_api, "_now", lambda: _at("2026-11-06T21:00:00+00:00"))
    crm_api._SNAPSHOT_CACHE.clear()
    d = client.get(f"{_BASE}/debts?kinds=reply&reply_older_than_min=0", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    item = next(i for i in d.json()["items"] if i["person_id"] == people["anna"])
    assert item["watcher_says_no_reply"] is False, item


# ── The rollback never scans the journal under the outbox lock ──


# ── /debts projections: promise_due, next_action_due, evidence, drift ──

_PROJ_KINDS = "promise_due,next_action_due,evidence_mismatch,status_drift"


def _debts(kinds: str = _PROJ_KINDS, **params: Any) -> dict[str, Any]:
    crm_api._SNAPSHOT_CACHE.clear()
    q = "&".join([f"kinds={kinds}", *(f"{k}={v}" for k, v in params.items())])
    d = client.get(f"{_BASE}/debts?{q}", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    return dict(d.json())


def _pin_api(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    monkeypatch.setattr(crm_api, "_now", lambda: at)


def test_debts_promise_and_next_action_due_until_closed(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """An open promise due today (MSK) or earlier and an open next action past
    its due_at are debts; kept / done ones disappear; counts follow."""
    pid = people["anna"]
    now = datetime.now(timezone.utc)
    due_date = (now + timedelta(days=2)).astimezone(crm_api.MSK).date().isoformat()
    r = client.post(f"{_BASE}/persons/{pid}/promises",
                    json={"kind": "pay", "due_date": due_date, "amount_minor": 222200,
                          "currency": "RUB"}, headers=_h())
    assert r.status_code == 201, r.text
    promise = r.json()["promise"]["id"]
    due_at = (now + timedelta(hours=1)).isoformat()
    r = client.post(f"{_BASE}/persons/{pid}/next-actions",
                    json={"kind": "call", "text": "позвонить про рассрочку", "due_at": due_at},
                    headers=_h())
    assert r.status_code == 201, r.text
    action = r.json()["next_action"]["id"]
    _pin_api(monkeypatch, now)
    d = _debts()
    assert d["items"] == [] and d["counts"] == {k: 0 for k in _PROJ_KINDS.split(",")}
    _pin_api(monkeypatch, now + timedelta(days=3))
    d = _debts()
    assert d["counts"]["promise_due"] == 1 and d["counts"]["next_action_due"] == 1, d["counts"]
    by_kind = {i["kind"]: i for i in d["items"]}
    p = by_kind["promise_due"]
    assert p["person_id"] == pid and p["display_name"] == "Анна"
    assert (p["promise_id"], p["promise_kind"], p["due_date"], p["amount_minor"],
            p["currency"]) == (promise, "pay", due_date, 222200, "RUB")
    a = by_kind["next_action_due"]
    assert (a["next_action_id"], a["action_kind"], a["text"], a["untrusted_text"]) == (
        action, "call", "позвонить про рассрочку", True)
    assert _at(a["due_at"]) == _at(due_at)
    assert "msg_id" not in p and "state" not in a  # fields of other kinds stay absent
    assert client.patch(f"{_BASE}/promises/{promise}", json={"state": "kept"},
                        headers=_h()).status_code == 200
    assert client.patch(f"{_BASE}/next-actions/{action}", json={"state": "done"},
                        headers=_h()).status_code == 200
    d = _debts()
    assert d["items"] == [] and d["counts"]["promise_due"] == 0
    assert d["counts"]["next_action_due"] == 0


def test_debts_evidence_mismatch_until_archived(people: dict[str, str], pg: PgCluster,
                                                clock: Any) -> None:
    """The reconciliation's evidence_mismatch (seen_inbound_msg_id never
    archived) is a debt; the message archived late closes it."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_inbound_msg_id=9)
    assert r.status_code == 201, r.text
    event = r.json()["contact_event_id"]
    _dm_batch([{"chat_tg_id": fx.TG_ANNA, "msg_id": 11, "author": "lead", "text": "Алло?",
                "sent_at": "2026-11-07T00:30:00+00:00"}])
    assert pg.value("select count(*) from crm_events where kind = 'evidence_mismatch'") == "1"
    d = _debts("evidence_mismatch")
    assert d["counts"] == {"evidence_mismatch": 1}
    item = d["items"][0]
    assert (item["kind"], item["person_id"], item["chat_tg_id"], item["msg_id"], item["key"],
            item["contact_event_id"]) == ("evidence_mismatch", people["anna"], fx.TG_ANNA, 9,
                                          "alpha", event)
    _dm(pg, fx.TG_ANNA, 9, "lead", "Это я писала", "2026-11-07T00:01:00+00:00")
    d = _debts("evidence_mismatch")
    assert d["items"] == [] and d["counts"] == {"evidence_mismatch": 0}


def test_debts_status_drift_past_the_rpc(people: dict[str, str], pg: PgCluster) -> None:
    """crm_state ≠ the primary application (written past the RPC)
    is a status_drift debt; the RPC's own writes are none; repaired → gone."""
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql("update crm_applications set lead_status = null, lead_status_reason = null, "
           "lead_status_note = null, lead_status_until = null, lead_status_at = null, "
           f"lead_status_by = null, lead_status_source = null where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    item = d["items"][0]
    assert (item["person_id"], item["state"], item["legacy"], item["application_id"]) == (
        pid, "postponed", "open", fx.APP_ANNA)
    # Repaired → gone; an older application closed long ago is no drift.
    pg.sql("update crm_applications set lead_status = 'postponed', "
           f"lead_status_reason = 'not_now', lead_status_until = '{_UNTIL}', "
           f"lead_status_at = now() - interval '1 minute' where id = '{fx.APP_ANNA}'")
    pg.sql("update crm_applications set lead_status = 'declined', "
           "lead_status_reason = 'price', lead_status_at = '2026-10-02T10:00:00Z' "
           f"where id = '{fx.APP_ANNA_OLD}'")
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    # The primary application closed AFTER the state's decision, past the RPC.
    pg.sql("update crm_applications set lead_status = 'declined', "
           "lead_status_reason = 'price', lead_status_until = null, "
           f"lead_status_at = now() + interval '1 minute' where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("postponed", "declined")


def test_debts_no_status_drift_from_the_rpcs_own_writes(people: dict[str, str],
                                                        pg: PgCluster) -> None:
    """A status written to a named application mirrors into the application it names (not the primary
    one), and a new application arrives open: neither is a write past the RPC."""
    # «Отказ» on the OLDER application: the RPC in legacy mode.
    out = _q(pg, f"select crm_set_status('{people['anna']}', '{fx.APP_ANNA_OLD}', "
                 "'{\"status\": \"declined\", \"reason\": \"price\"}', "
                 "jsonb_build_object('mode', 'legacy', 'actor', 'screen', 'actor_kind', "
                 f"'founder', 'actor_tg', {fx.FOUNDER}, 'founder_tg', {fx.FOUNDER}, "
                 "'at', now()))")
    assert out.get("written") is True, out
    st = _q(pg, f"select row_to_json(s) from crm_state s where person_id = '{people['anna']}'")
    assert st["status"] == "declined"
    assert pg.value(f"select lead_status from crm_applications where id = '{fx.APP_ANNA}'") \
        == ""
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    # Boris (declined, backfilled) applies again: the new primary application is open.
    pg.sql(f"select crm_backfill({fx.FOUNDER})")
    pg.sql(fx.app_sql(str(uuid.uuid4()), name="Борис", email="boris@example.com",
                      tg=fx.TG_BORIS, created="2026-11-07T10:00:00+00:00"))
    pg.sql("select crm_link_batch(1000, true)")
    assert _debts("status_drift")["counts"] == {"status_drift": 0}


def _postpone_anna(pid: str, pg: PgCluster) -> None:
    """Anna postponed through the API (mirrored into her primary application) and
    her OLDER application closed the same way long ago (a historical match)."""
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    pg.sql("update crm_applications set lead_status = 'postponed', "
           f"lead_status_reason = 'not_now', lead_status_until = '{_UNTIL}', "
           "lead_status_source = 'founder', lead_status_at = '2026-10-02T10:00:00Z' "
           f"where id = '{fx.APP_ANNA_OLD}'")
    assert _debts("status_drift")["counts"] == {"status_drift": 0}


def test_debts_status_drift_primary_cleared_while_an_older_application_matches(
        people: dict[str, str], pg: PgCluster) -> None:
    """The primary application the RPC mirrored into, cleared past the RPC
    without any stamp, is a drift even though an older application still holds
    the state's status (a historical match is no provenance)."""
    pid = people["anna"]
    _postpone_anna(pid, pg)
    pg.sql("update crm_applications set lead_status = null, lead_status_reason = null, "
           "lead_status_until = null, lead_status_at = null, lead_status_source = null, "
           f"lead_status_reopened_at = null where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"], d["items"][0]["application_id"]) \
        == ("postponed", "open", fx.APP_ANNA)


def test_debts_status_drift_primary_rewritten_seconds_after_the_rpc(
        people: dict[str, str], pg: PgCluster) -> None:
    """A write past the RPC stamped within seconds of the state's decision is
    a drift too – no time tolerance hides it, now or later."""
    pid = people["anna"]
    _postpone_anna(pid, pg)
    pg.sql("update crm_applications a set lead_status = 'declined', "
           "lead_status_reason = 'price', lead_status_until = null, "
           "lead_status_at = s.status_at + interval '2 seconds' "
           f"from crm_state s where s.person_id = '{pid}' and a.id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("postponed", "declined")


def test_debts_status_drift_past_the_rpc_after_a_legacy_mirror(
        people: dict[str, str], pg: PgCluster) -> None:
    """The legacy path mirrored the state into the older application (no
    drift, also after the same decision pressed again); the primary application
    written past the RPC afterwards – cleared without a stamp, or closed seconds
    later – is a drift."""
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    legacy = (f"select crm_set_status('{pid}', '{fx.APP_ANNA_OLD}', "
              "'{\"status\": \"declined\", \"reason\": \"price\"}', "
              "jsonb_build_object('mode', 'legacy', 'actor', 'screen', 'actor_kind', "
              f"'founder', 'actor_tg', {fx.FOUNDER}, 'founder_tg', {fx.FOUNDER}, "
              "'at', clock_timestamp()))")
    assert _q(pg, legacy).get("changed") is True
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    # The same «Отказ» again: the older application is re-stamped, the state stays.
    assert _q(pg, legacy).get("changed") is False
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql("update crm_applications set lead_status = null, lead_status_reason = null, "
           "lead_status_until = null, lead_status_at = null, lead_status_source = null, "
           f"lead_status_reopened_at = null where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("declined", "open")
    pg.sql("update crm_applications a set lead_status = 'no_response', "
           "lead_status_at = s.status_at + interval '2 seconds' "
           f"from crm_state s where s.person_id = '{pid}' and a.id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("declined", "no_response")


_RAW_CLEAR = ("update crm_applications set lead_status = null, lead_status_reason = null, "
              "lead_status_note = null, lead_status_until = null, lead_status_at = null, "
              "lead_status_by = null, lead_status_source = null "
              "where id = '{app}'")


def _legacy_press(pg: PgCluster, pid: str, app: str, status: str, reason: str) -> Any:
    """The status RPC on ``app``: the status RPC in legacy mode."""
    return _q(pg, f"select crm_set_status('{pid}', '{app}', "
                  f"'{{\"status\": \"{status}\", \"reason\": \"{reason}\"}}', "
                  "jsonb_build_object('mode', 'legacy', 'actor', 'screen', 'actor_kind', "
                  f"'founder', 'actor_tg', {fx.FOUNDER}, 'founder_tg', {fx.FOUNDER}, "
                  "'at', clock_timestamp()))")


def test_debts_status_drift_unstamped_write_after_a_legacy_mirror(
        people: dict[str, str], pg: PgCluster) -> None:
    """The state went to the OLDER application (legacy path),
    then the primary one changed postponed → no_response in psql WITHOUT a stamp:
    its old stamp is before the state's decision, so the timestamps alone call it
    «not written since». The write provenance sees the write."""
    pid = people["anna"]
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    assert _legacy_press(pg, pid, fx.APP_ANNA_OLD, "declined", "price").get("changed") is True
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql("update crm_applications set lead_status = 'no_response', "
           f"lead_status_until = null where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"], d["items"][0]["application_id"]) \
        == ("declined", "no_response", fx.APP_ANNA)


def test_debts_status_drift_unstamped_clear_keeping_the_reopen_stamp(
        people: dict[str, str], pg: PgCluster) -> None:
    """An open application is stamped by lead_status_reopened_at;
    the primary one cleared in psql with that old stamp left in place looks
    untouched to the timestamps (the stamp is older than the state's decision)."""
    pid = people["anna"]
    pg.sql("update crm_applications set lead_status_reopened_at = '2026-10-01T10:00:00Z' "
           f"where id = '{fx.APP_ANNA}'")
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    assert _legacy_press(pg, pid, fx.APP_ANNA_OLD, "declined", "price").get("changed") is True
    assert _legacy_press(pg, pid, fx.APP_ANNA_OLD, "declined", "price").get("changed") is False
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql(_RAW_CLEAR.format(app=fx.APP_ANNA)
           + "; update crm_applications set lead_status_reopened_at = "
           f"'2026-10-01T10:00:00Z' where id = '{fx.APP_ANNA}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("declined", "open")


def test_debts_status_drift_primary_repress_then_an_unstamped_clear(
        people: dict[str, str], pg: PgCluster) -> None:
    """OLD declined → the primary application pressed the same
    «Отказ» (re-stamped, no state change) → OLD postponed (the state moves on, the
    primary stays declined by the RPC: no drift) → the primary cleared in psql:
    a drift, the RPC's last word on it is a different one."""
    pid = people["anna"]
    assert _legacy_press(pg, pid, fx.APP_ANNA_OLD, "declined", "price").get("changed") is True
    assert _legacy_press(pg, pid, fx.APP_ANNA, "declined", "price").get("changed") is False
    assert _legacy_press(pg, pid, fx.APP_ANNA_OLD, "postponed", "not_now").get("changed") is True
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql(_RAW_CLEAR.format(app=fx.APP_ANNA))
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["state"], d["items"][0]["legacy"]) == ("postponed", "open")


def test_status_provenance_recorder_marks_raw_and_rpc_writes(
        people: dict[str, str], pg: PgCluster) -> None:
    """every write of lead_status leaves one provenance row per application:
    ``rpc`` from inside the status RPCs, ``external`` from anywhere else; a raw
    write that assigns the value it already has changes nothing; a new open
    application needs no evidence, a new closed one is external."""
    pid = people["anna"]
    rows = lambda: _q(pg, "select coalesce(json_object_agg(application_id, "  # noqa: E731
                          "json_build_array(origin, write_version)), '{}') "
                          "from crm_application_status_provenance")
    base = rows()
    assert fx.APP_ANNA not in base
    r = client.post(f"{_BASE}/persons/{pid}/status",
                    json={"status": "postponed", "reason": "not_now", "until": _UNTIL},
                    headers=_h())
    assert r.status_code == 200, r.text
    assert rows()[fx.APP_ANNA] == ["rpc", 1]
    pg.sql("update crm_applications set lead_status = 'postponed', "
           f"lead_status_note = 'x' where id = '{fx.APP_ANNA}'")  # same value
    assert rows()[fx.APP_ANNA] == ["rpc", 1]
    pg.sql("update crm_applications set lead_status = 'declined', "
           f"lead_status_reason = 'price', lead_status_until = null where id = '{fx.APP_ANNA}'")
    assert rows()[fx.APP_ANNA] == ["external", 2]
    new_open, new_closed = str(uuid.uuid4()), str(uuid.uuid4())
    pg.sql(fx.app_sql(new_open, name="Нина", email="nina@example.com", tg=None,
                      created="2026-11-07T10:00:00+00:00"))
    pg.sql(fx.app_sql(new_closed, name="Олег", email="oleg@example.com", tg=None,
                      created="2026-11-07T10:01:00+00:00", lead_status="declined",
                      lead_status_reason="price"))
    after = rows()
    assert new_open not in after and after[new_closed] == ["external", 1]


def _reopen_evidence(pg: PgCluster, tg: int) -> None:
    """The person's own fresh message in the archive (the auto-reopen evidence)."""
    pg.sql(fx.dm_sql(tg, 40, "lead", "Я вернулся",
                     (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()))


def test_status_provenance_marks_the_auto_reopen_by_application_as_rpc(
        people: dict[str, str], pg: PgCluster) -> None:
    """crm_inbound reopening a closed application is a status
    RPC write: ``rpc``, no drift."""
    pg.sql(f"select crm_backfill({fx.FOUNDER})")
    _reopen_evidence(pg, fx.TG_BORIS)
    out = _q(pg, f"select crm_inbound(jsonb_build_array('{fx.APP_BORIS}'), "
                 "now() - interval '1 minute', '{}')")
    assert out == {"reopened_people": 1, "reopened_applications": 1}
    assert pg.value("select origin from crm_application_status_provenance "
                    f"where application_id = '{fx.APP_BORIS}'") == "rpc"
    assert _debts("status_drift")["counts"] == {"status_drift": 0}


def test_status_provenance_marks_the_auto_reopen_by_telegram_id_as_rpc(
        people: dict[str, str], pg: PgCluster) -> None:
    """crm_inbound_tg is a status RPC write too."""
    pg.sql(f"select crm_backfill({fx.FOUNDER})")
    _reopen_evidence(pg, fx.TG_IRA)
    out = _q(pg, f"select crm_inbound_tg(jsonb_build_array({fx.TG_IRA}), "
                 "now() - interval '1 minute', '{}')")
    assert out == {"reopened_people": 1, "reopened_applications": 1}
    assert pg.value("select origin from crm_application_status_provenance "
                    f"where application_id = '{fx.APP_IRA}'") == "rpc"
    assert _debts("status_drift")["counts"] == {"status_drift": 0}


def test_debts_status_drift_without_provenance_keeps_the_timestamps(
        people: dict[str, str], pg: PgCluster) -> None:
    """an application never written since the recorder was installed has no
    provenance row: its drift is judged by the stamps as before (no 503, no blanket
    «unknown»)."""
    pid = people["anna"]
    _postpone_anna(pid, pg)
    pg.sql("truncate crm_application_status_provenance")
    pg.sql("set session_replication_role = replica; update crm_applications "
           "set lead_status = 'declined', lead_status_reason = 'price', "
           "lead_status_until = null, lead_status_at = now() + interval '1 minute' "
           f"where id = '{fx.APP_ANNA}'; set session_replication_role = origin")
    assert _debts("status_drift")["counts"] == {"status_drift": 1}  # a stamped write
    pg.sql("set session_replication_role = replica; "
           f"{_RAW_CLEAR.format(app=fx.APP_ANNA)}; set session_replication_role = origin")
    assert _debts("status_drift")["counts"] == {"status_drift": 1}


_MIGRATOR = "crm_migrator"


def _hand_0130_objects_to(pg: PgCluster, owner: str) -> None:
    """Every object the schema touches, owned by ``owner``."""
    pg.sql(f"""do $$
declare f regprocedure;
begin
  alter table public.crm_applications owner to {owner};
  if to_regclass('public.crm_application_status_provenance') is not null then
    alter table public.crm_application_status_provenance owner to {owner};
  end if;
  for f in select p.oid::regprocedure from pg_proc p
            where p.pronamespace = 'public'::regnamespace
              and p.proname in ('crm_status_observe', 'crm_debt_projections',
                                'crm_set_status', 'crm_inbound', 'crm_inbound_tg')
  loop
    execute format('alter function %s owner to %I', f, '{owner}');
  end loop;
end $$""")


def test_debts_status_drift_of_a_merged_person(people: dict[str, str], pg: PgCluster) -> None:
    """The set-based drift: a person merged into another counts under the root
    today – the CRM row and the application of the merged person included."""
    pg.sql(f"select crm_backfill({fx.FOUNDER})")
    pg.sql(f"update crm_people set merged_into = '{people['vera']}' "
           f"where id = '{people['boris']}'")
    assert _debts("status_drift")["counts"] == {"status_drift": 0}
    pg.sql("update crm_applications a set lead_status = 'postponed', "
           "lead_status_until = '2026-12-01', lead_status_at = s.status_at + interval '1 second' "
           f"from crm_state s where s.person_id = '{people['boris']}' "
           f"and a.id = '{fx.APP_BORIS}'")
    d = _debts("status_drift")
    assert d["counts"] == {"status_drift": 1}
    assert (d["items"][0]["person_id"], d["items"][0]["state"], d["items"][0]["legacy"],
            d["items"][0]["application_id"]) == (people["vera"], "declined", "postponed",
                                                 fx.APP_BORIS)


def test_debts_projection_of_a_person_outside_the_snapshot_has_no_status(
        people: dict[str, str], pg: PgCluster,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A projection row whose person the snapshot does not hold (no source
    row of theirs is in it) carries no made-up status «open» – status is
    omitted, the person id stays; a person in the snapshot keeps hers."""
    _pin_api(monkeypatch, datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc))
    ghost = str(uuid.uuid4())
    pg.sql(f"insert into crm_people (id) values ('{ghost}')")
    pg.sql("insert into crm_promises (person_id, kind, due_date, source, set_by) values "
           f"('{ghost}', 'decide', '2026-11-10', 'agent', 'alpha'), "
           f"('{people['boris']}', 'decide', '2026-11-11', 'agent', 'alpha')")
    items = {i["person_id"]: i for i in _debts("promise_due")["items"]}
    assert set(items) == {ghost, people["boris"]}
    assert "status" not in items[ghost], items[ghost]
    assert items[ghost]["display_name"] is None
    assert items[people["boris"]]["status"] == "declined"


def _projections_answer(monkeypatch: pytest.MonkeyPatch, http: int) -> None:
    """PostgREST answers POST /rpc/crm_debt_projections with ``http`` (404:
    the function is not there – schema not installed yet)."""
    real = db.crm_people_rpc

    async def rpc(name: str, body: dict[str, Any], **kw: Any) -> Any:
        if name == "crm_debt_projections":
            db._raise_for_status_sanitized(httpx.Response(
                http, request=httpx.Request("POST", f"http://pgrst/rest/v1/rpc/{name}")), name)
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", rpc)


def test_debts_without_the_projections_migration_degrade(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture) -> None:
    """CRM_CONTACTS on but missing (the RPC is 404): /debts still
    answers with every other kind; the projection kinds are dropped (no count
    – not a false zero) and a warning is logged."""
    _projections_answer(monkeypatch, 404)
    with caplog.at_level(logging.WARNING, logger="app.crm_api"):
        crm_api._SNAPSHOT_CACHE.clear()
        d = client.get(f"{_BASE}/debts", headers=_h(idem=None))
    assert d.status_code == 200, d.text
    counts = d.json()["counts"]
    assert {"reply", "followup_due", "postpone_expired", "blind_spot",
            "unlogged_outbound"} <= set(counts), counts
    assert not set(counts) & {"promise_due", "next_action_due", "evidence_mismatch",
                              "status_drift"}, counts
    assert any("crm_debt_projections" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)
    # Only projection kinds asked for: an empty answer, still 200.
    d = _debts("status_drift")
    assert d["items"] == [] and d["counts"] == {}


def test_debts_projections_failing_otherwise_is_still_503(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """A DB failure of the projections (not a missing function) stays 503:
    retry, never a silently shorter list."""
    _projections_answer(monkeypatch, 500)
    crm_api._SNAPSHOT_CACHE.clear()
    d = client.get(f"{_BASE}/debts", headers=_h(idem=None))
    assert d.status_code == 503, d.text


def test_debts_projection_pages_never_skip_or_repeat(people: dict[str, str], pg: PgCluster,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Several projection debts of one person and of others, one page at a time:
    the pages are the full list in order, the counts the real ones."""
    _pin_api(monkeypatch, datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc))
    rows = []
    for who in ("anna", "anna", "ira", "boris", "anna"):
        rows.append(f"('{people[who]}', 'decide', '2026-11-1{len(rows) % 3}', 'agent', 'alpha')")
    pg.sql("insert into crm_promises (person_id, kind, due_date, source, set_by) values "
           + ", ".join(rows))
    pg.sql("insert into crm_next_actions (person_id, kind, due_at, set_by) values "
           f"('{people['ira']}', 'reply', '2026-11-19T10:00:00Z', 'alpha')")
    full = _debts(limit=100)
    assert full["counts"]["promise_due"] == 5 and full["counts"]["next_action_due"] == 1
    kinds = [i["kind"] for i in full["items"]]
    assert kinds == ["promise_due"] * 5 + ["next_action_due"], kinds
    dates = [i["due_date"] for i in full["items"][:5]]
    assert dates == sorted(dates)
    seen, cursor = [], None
    while True:
        # One item a page: every boundary, also inside one (rank, date, person).
        page = _debts(limit=1, **({"cursor": cursor} if cursor else {}))
        seen += [(i["kind"], i.get("promise_id") or i.get("next_action_id"))
                 for i in page["items"]]
        assert page["counts"] == full["counts"]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == [(i["kind"], i.get("promise_id") or i.get("next_action_id"))
                    for i in full["items"]]
    # Every kind together (named explicitly: they fit the kinds parameter): the
    # projections come after the F2 / F4 kinds.
    every = _debts(kinds=",".join(crm_api.debt_kinds()), limit=100, reply_older_than_min=0)
    ranks = [i["kind"] for i in every["items"]]
    assert ranks.index("promise_due") > max(
        (n for n, k in enumerate(ranks) if k in crm_api.DEBT_KINDS), default=-1)


def test_model_lists_the_projection_kinds(people: dict[str, str]) -> None:
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    kinds = [k["kind"] for k in m["debt_kinds"]]
    assert kinds[-4:] == ["promise_due", "next_action_due", "evidence_mismatch", "status_drift"]


# ── Client care on the owner's word ──────────────────────────
# A buyer or a person who wrote can receive service messages (a call link,
# files, a reminder) at any hour, with the owner's order identified by a
# reusable owner_ref (stored as sha256 only).
# Sales outreach to buyers stays closed (row 7 for every other purpose).

_NIGHT = "2026-11-07T20:00:00+00:00"  # 23:00 MSK: outside the follow-up window


def _care(pid: str, owner_ref: str | None = "owner-msg-1", text: str = "Ссылка на созвон",
          **body: Any) -> Any:
    extra: dict[str, Any] = {"purpose": "client_care", "text_sha256": _sha(text), **body}
    if owner_ref is not None:
        extra["owner_ref"] = owner_ref
    return _reserve(pid, **extra)


def test_client_care_buyer_passes_at_night(people: dict[str, str], pg: PgCluster,
                                           clock: Any) -> None:
    clock(_NIGHT)
    r = _care(people["gleb"])
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["rule"], body["purpose"], body["state"]) == ("client_care", "client_care",
                                                             "reserved")
    row = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert (row["rule"], row["purpose"], row["key_name"]) == ("client_care", "client_care",
                                                             "alpha")
    assert row["owner_ref_sha256"] == _sha("owner-msg-1")
    assert _patch(body["contact_event_id"], state="sent").status_code == 200


def test_client_care_needs_owner_ref(people: dict[str, str], pg: PgCluster,
                                     clock: Any) -> None:
    clock(_NIGHT)
    r = _care(people["gleb"], owner_ref=None)
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert "owner_ref" in json.dumps(r.json()["error"].get("details"))
    assert pg.value("select count(*) from crm_contact_permits") == "0"


@pytest.mark.parametrize("purpose", ["reply", "service", "followup"])
def test_owner_ref_with_another_purpose_is_400(people: dict[str, str], purpose: str,
                                               clock: Any) -> None:
    clock(_NIGHT)
    r = _reserve(people["gleb"], purpose=purpose, owner_ref="owner-msg-1")
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert "owner_ref" in json.dumps(r.json()["error"].get("details"))
    assert "owner-msg-1" not in r.text


def test_client_care_lead_with_dialogue_passes_at_night(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    _anna_answered(pg)
    r = _care(people["anna"])
    assert r.status_code == 201, r.text
    assert (r.json()["rule"], r.json()["state"]) == ("client_care", "reserved")
    assert pg.value("select owner_ref_sha256 from crm_contact_permits") == _sha("owner-msg-1")


@pytest.mark.parametrize(("who", "code"), [("boris", "NEVER_WROTE"), ("vera", "INBOUND_UNKNOWN")])
def test_client_care_without_inbound_keeps_ordinary_refusal(
        people: dict[str, str], pg: PgCluster, clock: Any, who: str, code: str) -> None:
    clock(_NIGHT)
    r = _care(people[who])
    assert r.status_code == 409 and _code(r) == code, r.text
    for purpose in ("followup", "first_touch"):
        ordinary = _reserve(people[who], purpose=purpose)
        assert ordinary.status_code == 409 and _code(ordinary) == code, ordinary.text
        assert r.json()["error"] == ordinary.json()["error"]
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_client_care_unknown_coverage_accepts_new_inbound_evidence(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = _zoya(pg)
    r = _care(pid, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 201 and r.json()["rule"] == "client_care", r.text


def test_client_care_evidence_is_stored_and_reconciled(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = _zoya(pg)
    r = _care(pid, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 201, r.text
    permit_id = r.json()["permit_id"]
    permit = _q(pg, "select row_to_json(p) from crm_contact_permits p")
    assert (permit["evidence_chat_tg_id"], permit["evidence_msg_id"]) == (TG_ZOYA, 7)
    reserved = _q(pg, "select row_to_json(e) from crm_events e "
                      f"where id = {r.json()['contact_event_id']}")
    assert (reserved["kind"], reserved["ref_chat_tg_id"], reserved["ref_msg_id"]) == (
        "contact_reserved", TG_ZOYA, 7)
    # The archive has since reached this chat. Run the archive's reconciliation
    # RPC twice to prove that the missing evidence is audited only once.
    for msg_id, minute, expected in [(8, 30, 1), (9, 40, 0)]:
        at = f"2026-11-07T20:{minute}:00+00:00"
        _dm(pg, TG_ZOYA, msg_id, "lead", "Алло", at)
        messages = json.dumps([{"chat_tg_id": TG_ZOYA, "msg_id": msg_id,
                                "author": "lead", "sent_at": at}])
        result = _q(pg, f"select crm_reconcile('{messages}', '{{}}')")
        assert result["evidence_mismatch"] == expected, result
    event = _q(pg, "select json_agg(e) from crm_events e where kind = 'evidence_mismatch'")
    assert len(event) == 1
    assert (event[0]["person_id"], event[0]["ref_chat_tg_id"], event[0]["ref_msg_id"],
            event[0]["payload"]["permit_id"]) == (pid, TG_ZOYA, 7, permit_id)


def test_client_care_unknown_coverage_rejects_stale_evidence(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = _zoya(pg)
    _dm(pg, TG_ZOYA, 8, "founder", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    r = _care(pid, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


@pytest.mark.parametrize(("stage", "inbound", "outbound", "refusal"), [
    ("awaiting", "2026-11-19T10:03:00+03:00", "2026-11-19T10:05:00+03:00", "TOO_SOON"),
    ("terms", "2026-11-18T16:18:00+03:00", "2026-11-18T16:21:00+03:00", "FOLLOWUP_LIMIT"),
], ids=["awaiting", "terms"])
@pytest.mark.parametrize("coverage", ["unknown", "known"])
def test_client_care_archived_lead_after_an_answer(
        people: dict[str, str], pg: PgCluster, clock: Any, stage: str,
        inbound: str, outbound: str, refusal: str, coverage: str) -> None:
    pid = people["anna"]
    if stage == "terms":
        _anna_answered(pg)
        clock("2026-11-17T12:00:00+03:00")
        prior = _reserve(pid, purpose="followup")
        assert prior.status_code == 201 and prior.json()["rule"] == "followup", prior.text
        assert _patch(prior.json()["contact_event_id"], state="sent").status_code == 200
        pg.sql("update crm_applications set ai_pay_later = false, ai_pay_by = null, "
               f"terms_sent_at = '{outbound}' where id = '{fx.APP_ANNA}'")
        crm_api._LEADS_CACHE.clear()
    _lead_wrote(pg, 5, "Спасибо за условия", inbound)
    _dm(pg, fx.TG_ANNA, 6, "founder", "Будем на связи", outbound)
    pg.sql(f"update crm_applications set last_founder_msg_at = '{outbound}', "
           f"last_sender = 'founder' where id = '{fx.APP_ANNA}'")
    if coverage == "unknown":
        # The archive holds the dialogue on Anna's first chat. Her second
        # Telegram identity has no archive coverage.
        pg.sql("insert into crm_person_owners (kind, value, person_id, basis) "
               f"values ('tg_id', '{TG_ZOYA}', '{pid}', 'manual')")

    clock("2026-11-20T10:00:00+03:00")
    card = client.get(f"{_BASE}/persons/{pid}", headers=_h(idem=None)).json()
    debt = card["reply_debt"]
    assert (card["stage"], debt["coverage"], debt["owes_reply"]) == (stage, coverage, False)
    assert _at(debt["last_inbound_at"]) == _at(inbound)
    assert _at(debt["last_outbound_at"]) == _at(outbound)
    strict = _reserve(pid, purpose="followup")
    assert (strict.status_code, _code(strict)) == (
        409, refusal if coverage == "known" else "INBOUND_UNKNOWN"), strict.text
    if coverage == "known":
        details = strict.json()["error"]["details"]
        if stage == "terms":
            assert _at(details["last_followup_at"]) == _at("2026-11-17T12:00:00+03:00")
        else:
            assert _at(details["last_outbound_at"]) == _at(outbound)
    else:
        # the founder mode still evaluates pacing under incomplete coverage.
        probe = _reserve(pid, key=_OWNER, purpose="followup")
        assert probe.status_code == 201, probe.text
        assert refusal in {w["code"] for w in probe.json()["warnings"]}, probe.text
        assert _patch(probe.json()["contact_event_id"], key=_OWNER, state="failed").status_code == 200

    care = _care(pid)
    assert care.status_code == 201 and care.json()["purpose"] == "client_care", care.text
    assert _patch(care.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-20T10:05:00+03:00")
    later = _reserve(pid, purpose="followup")
    if coverage == "known":
        assert (later.status_code, _code(later)) == (409, "FOLLOWUP_LIMIT"), later.text
        details = later.json()["error"]["details"]
    else:
        assert (later.status_code, _code(later)) == (409, "INBOUND_UNKNOWN"), later.text
        soft = _reserve(pid, key=_OWNER, purpose="followup")
        assert soft.status_code == 201, soft.text
        details = next(w["details"] for w in soft.json()["warnings"]
                       if w["code"] == "FOLLOWUP_LIMIT"
                       and "followups_since_inbound" in w.get("details", {}))
    assert (details["turns_since_inbound"], details["followups_since_inbound"]) == (2, 1)


def test_client_care_archived_founder_and_registration_stamp_do_not_prove_inbound(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = _kira(pg)
    _dm(pg, TG_ZOYA, 8, "founder", "Здравствуйте", "2026-11-06T19:00:00+00:00")
    debt = client.get(f"{_BASE}/persons/{pid}", headers=_h(idem=None)).json()["reply_debt"]
    assert debt["last_inbound_at"] and debt["reply_unknown"]
    r = _care(pid)
    assert (r.status_code, _code(r)) == (409, "INBOUND_UNKNOWN"), r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_client_care_unknown_coverage_accepts_logged_inbound_on_another_channel(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = people["vera"]
    r = client.post(f"{_BASE}/persons/{pid}/contact-events", headers=_h(),
                    json={"direction": "inbound", "channel": "email", "ref": "mail-1"})
    assert r.status_code == 201, r.text
    for purpose in ("followup", "first_touch"):
        ordinary = _reserve(pid, channel="call", purpose=purpose)
        assert (ordinary.status_code, _code(ordinary)) == (409, "INBOUND_UNKNOWN"), ordinary.text
    r = _care(pid, channel="call")
    assert r.status_code == 201 and r.json()["rule"] == "client_care", r.text


@pytest.mark.parametrize(("status", "code"), [
    ("no_response", "PERSON_CLOSED"), ("postponed", "PERSON_POSTPONED"),
])
def test_client_care_lead_bypasses_closed_and_postponed(
        people: dict[str, str], pg: PgCluster, clock: Any, status: str, code: str) -> None:
    clock(_NIGHT)
    _anna_answered(pg)
    pid = people["anna"]
    until = "'2026-12-01'" if status == "postponed" else "null"
    pg.sql("insert into crm_state (person_id, status, status_reason, status_until, "
           f"status_source, version) values ('{pid}', '{status}', 'not_now', {until}, 'agent', 1)")
    for purpose in ("followup", "first_touch"):
        r = _reserve(pid, purpose=purpose)
        assert r.status_code == 409 and _code(r) == code, r.text
    r = _care(pid)
    assert r.status_code == 201 and r.json()["rule"] == "client_care", r.text


def test_client_care_lead_dnc_blocks_before_eligibility(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = people["anna"]
    pg.sql("insert into crm_dnc (person_id, channel, set_by) "
           f"values ('{pid}', 'founder_dm', 'founder')")
    r = _care(pid)
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_client_care_lead_permit_counts_as_followup_after_an_answer(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pid = people["anna"]
    care = _care(pid)
    assert care.status_code == 201, care.text
    assert _patch(care.json()["contact_event_id"], state="sent").status_code == 200
    for purpose in ("followup", "first_touch"):
        r = _reserve(pid, purpose=purpose)
        assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
        assert r.json()["error"]["details"]["followups_since_inbound"] == 1
    another = _care(pid, owner_ref="owner-msg-2", text="Материалы")
    assert another.status_code == 201, another.text


def test_client_care_dnc_and_opt_out_still_block(people: dict[str, str], pg: PgCluster,
                                                 clock: Any) -> None:
    clock(_NIGHT)
    pid = people["gleb"]
    pg.sql("insert into crm_bot_users (tg_id, username, first_seen, last_seen, opted_out) "
           f"values ({fx.TG_GLEB}, 'gleb_w', '2026-10-07T10:00:00+00:00', "
           "'2026-10-07T10:00:00+00:00', true)")
    pg.sql("select crm_link_batch(1000, true)")
    r = _care(pid)
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED", r.text
    pg.sql(f"update crm_bot_users set opted_out = false where tg_id = {fx.TG_GLEB}")
    pg.sql("insert into crm_dnc (person_id, channel, set_by) "
           f"values ('{pid}', 'all', 'founder')")
    r = _care(pid, owner_ref="owner-msg-2")
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_buyer_service_and_followup_still_no_outreach(people: dict[str, str], pg: PgCluster,
                                                      clock: Any) -> None:
    """Row 7 is untouched for every purpose but client_care."""
    clock("2026-11-07T11:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 1, "lead", "Оплатил", "2026-11-05T10:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 2, "founder", "Спасибо!", "2026-11-05T10:10:00+00:00")
    for purpose in ("service", "followup", "payment_reminder"):
        for channel in ("founder_dm", "other"):
            r = _reserve(people["gleb"], purpose=purpose, channel=channel)
            assert r.status_code == 409 and _code(r) == "PERSON_BOUGHT_NO_OUTREACH", (
                purpose, channel, r.text)


@pytest.mark.parametrize("who", ["gleb", "anna"])
def test_client_care_parallel_exactly_one_passes(people: dict[str, str], pg: PgCluster,
                                                 clock: Any, who: str) -> None:
    clock(_NIGHT)
    pid = people[who]
    results: list[tuple[int, str | None]] = []
    lock = threading.Lock()
    gate = threading.Barrier(4)

    def call(n: int) -> None:
        own = TestClient(app, raise_server_exceptions=False)
        gate.wait()
        r = own.post(f"{_BASE}/persons/{pid}/contact-events",
                     json={"channel": "founder_dm", "purpose": "client_care",
                           "owner_ref": "owner-msg-1", "text_sha256": _sha(f"care {n}")},
                     headers=_h())
        with lock:
            results.append((r.status_code, _code(r)))

    threads = [threading.Thread(target=call, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=lambda x: x[0]) == [(201, None)] + [
        (409, "CLIENT_CARE_PENDING")] * 3, results
    assert pg.value("select count(*) from crm_contact_permits") == "1"


@pytest.mark.parametrize("who", ["gleb", "anna"])
def test_client_care_reuses_owner_ref_within_cap_and_replays(
        people: dict[str, str], pg: PgCluster, clock: Any, who: str) -> None:
    clock(_NIGHT)
    pid = people[who]
    idem = str(uuid.uuid4())
    first = _care(pid, idem=idem)
    assert first.status_code == 201, first.text
    # Retry: the same request with the same Idempotency-Key answers the same.
    again = _care(pid, idem=idem)
    assert again.status_code == 201 and again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert _patch(first.json()["contact_event_id"], state="sent").status_code == 200
    for minute, message in [(15, "Подтверждение"), (30, "Файлы")]:
        clock(f"2026-11-07T20:{minute}:00+00:00")
        r = _care(pid, text=message)
        assert r.status_code == 201, r.text
        assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    r = _care(pid, text="Расписание")
    assert (r.status_code, _code(r)) == (429, "CLIENT_CARE_CAP"), r.text
    assert pg.value("select count(*) from crm_contact_permits") == "3"
    assert _sent_of(pg, "owner-msg-1") == "3"
    replay = _care(pid, idem=idem)
    assert replay.status_code == 201 and replay.json() == first.json(), replay.text
    assert replay.headers["idempotent-replayed"] == "true"


def test_client_care_second_while_reserved_is_refused(people: dict[str, str],
                                                      pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    pid = people["gleb"]
    assert _care(pid).status_code == 201
    r = _care(pid, text="Напоминание")
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_PENDING", r.text
    # Past its TTL the reservation no longer blocks a new one.
    clock("2026-11-07T20:11:00+00:00")
    r = _care(pid, text="Напоминание")
    assert r.status_code == 201, r.text


def test_client_care_duplicate_text_is_refused(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock(_NIGHT)
    pid = people["gleb"]
    r = _care(pid)
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-08T08:00:00+00:00")  # inside duplicate_hours (24 h)
    r = _care(pid)
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_DUPLICATE_TEXT", r.text
    r = _care(pid, owner_ref="owner-msg-2")
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_DUPLICATE_TEXT", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "1"
    # Past the window the same text passes only on a new order.
    clock("2026-11-08T21:00:00+00:00")
    r = _care(pid)
    assert (r.status_code, _code(r)) == (409, "CLIENT_CARE_DUPLICATE_TEXT"), r.text
    r = _care(pid, owner_ref="owner-msg-2")
    assert r.status_code == 201, r.text


def test_client_care_daily_cap_is_429(people: dict[str, str], pg: PgCluster,
                                      clock: Any) -> None:
    pid = people["gleb"]
    for n in range(3):
        clock(f"2026-11-07T2{n}:00:00+00:00")
        r = _care(pid, owner_ref=f"owner-msg-{n}", text=f"care {n}")
        assert r.status_code == 201, r.text
        assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-07T23:00:00+00:00")
    r = _care(pid, owner_ref="owner-msg-3", text="care 3")
    assert r.status_code == 429 and _code(r) == "CLIENT_CARE_CAP", r.text
    details = r.json()["error"]["details"]
    assert details["cap"] == 3
    assert _at(details["next_allowed_at"]) == _at("2026-11-08T20:00:00+00:00")
    assert int(r.headers["retry-after"]) == 21 * 3600
    # The cap lives in the policy row.
    pg.sql("update crm_policy set client_care_per_day = 4")
    assert _care(pid, owner_ref="owner-msg-3", text="care 3").status_code == 201


def test_client_care_does_not_use_the_key_followup_cap(people: dict[str, str], pg: PgCluster,
                                                       clock: Any) -> None:
    pg.sql("update crm_policy set key_followups_per_day = 1")
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")  # 14:00 MSK, 24.5 h after our answer to Anna
    r = _care(people["gleb"])
    assert r.status_code == 201, r.text
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text


def test_client_care_event_keeps_only_the_hash(people: dict[str, str], pg: PgCluster,
                                               clock: Any,
                                               caplog: pytest.LogCaptureFixture) -> None:
    clock(_NIGHT)
    raw = "owner-msg-raw-4242"
    with caplog.at_level(logging.DEBUG):
        r = _care(people["gleb"], owner_ref=raw)
    assert r.status_code == 201, r.text
    ev = _q(pg, "select row_to_json(e) from crm_events e "
                f"where id = {r.json()['contact_event_id']}")
    assert ev["kind"] == "contact_reserved"
    assert ev["payload"]["rule"] == "client_care"
    assert ev["payload"]["owner_ref_sha256"] == hashlib.sha256(raw.encode()).hexdigest()
    assert ev["payload"]["key_name"] == "alpha" and ev["actor"] == "alpha"
    dump = pg.value("select concat_ws(' ', (select json_agg(e)::text from crm_events e), "
                    "(select json_agg(p)::text from crm_contact_permits p), "
                    "(select json_agg(a)::text from crm_audit a), "
                    "(select json_agg(i)::text from crm_idempotency i))")
    assert raw not in dump
    assert raw not in caplog.text


@pytest.mark.parametrize("who", ["gleb", "anna"])
def test_client_care_db_failure_leaves_no_permit(
        people: dict[str, str], pg: PgCluster, clock: Any, who: str) -> None:
    clock(_NIGHT)
    pid = people[who]
    pg.sql("alter table crm_contact_permits add constraint t_block "
           "check (rule <> 'client_care') not valid")
    try:
        r = _care(pid)
        assert (r.status_code, _code(r)) == (503, "CRM_UNAVAILABLE"), r.text
        assert pg.value("select count(*) from crm_contact_permits") == "0"
        assert pg.value("select count(*) from crm_events "
                        "where kind = 'contact_reserved'") == "0"
    finally:
        pg.sql("alter table crm_contact_permits drop constraint t_block")
    assert _care(pid).status_code == 201


def test_model_lists_client_care(people: dict[str, str]) -> None:
    m = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert "client_care" in m["contact"]["purposes"]
    rows = [row for row in m["contact"]["check_order"] if "client_care" in row]
    assert len(rows) == 1 and "owner_ref" in rows[0], m["contact"]["check_order"]
    assert m["contact"]["client_care_per_day"] == 3


def test_two_call_reply_route_for_a_buyer_on_other(people: dict[str, str], pg: PgCluster,
                                                   clock: Any) -> None:
    """The route for a support group: the client
    wrote in the group → log that inbound on channel other → reserve service →
    PATCH sent. One answer per logged inbound."""
    pid = people["gleb"]
    clock("2026-11-07T20:00:00+00:00")
    r = client.post(f"{_BASE}/persons/{pid}/contact-events",
                    json={"direction": "inbound", "channel": "other", "ref": "group-msg-1"},
                    headers=_h())
    assert r.status_code == 201, r.text
    clock("2026-11-07T20:00:05+00:00")
    r = _reserve(pid, channel="other", purpose="service")
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-07T20:00:10+00:00")
    r = _reserve(pid, channel="other", purpose="service", text_sha256=_sha("second"))
    assert r.status_code == 409 and _code(r) == "PERSON_BOUGHT_NO_OUTREACH", r.text


def test_same_instant_inbound_and_permits_on_other_pinned(people: dict[str, str],
                                                          pg: PgCluster,
                                                          clock: Any) -> None:
    """Pins today's ordering edge (not a fix): under ONE pinned clock the
    inbound on other and our permits carry the same created_at, and
    crm_turns sorts a permit before an inbound of the same instant – so
    our earlier answer reads as older than the inbound and a second reply
    passes. A real clock moves between requests (see the test above)."""
    pid = people["gleb"]
    clock("2026-11-07T20:00:00+00:00")
    r = client.post(f"{_BASE}/persons/{pid}/contact-events",
                    json={"direction": "inbound", "channel": "other", "ref": "group-msg-1"},
                    headers=_h())
    assert r.status_code == 201, r.text
    first = _reserve(pid, channel="other", purpose="service")
    assert first.status_code == 201 and first.json()["rule"] == "reply", first.text
    assert _patch(first.json()["contact_event_id"], state="sent").status_code == 200
    second = _reserve(pid, channel="other", purpose="service", text_sha256=_sha("second"))
    assert second.status_code == 201 and second.json()["rule"] == "reply", second.text


# ── client_care limits ──────────────────
# Every permit whose state is not «failed» counts for duplicate text and
# the cap. An expired / cleared reservation may still have gone out.

def _sent_of(pg: PgCluster, owner_ref: str) -> str:
    return pg.value("select count(*) from crm_contact_permits "
                    f"where owner_ref_sha256 = '{_sha(owner_ref)}' "
                    "and state in ('sent', 'confirmed')")


def test_client_care_expired_reservation_keeps_duplicate_text(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Reserve, the TTL passes unreported (channel other: cleared at once),
    the same request again → refused; the late PATCH sent → one counted send."""
    pid = people["gleb"]
    clock(_NIGHT)
    first = _care(pid, channel="other", owner_ref="123", text="Ссылка")
    assert first.status_code == 201, first.text
    clock("2026-11-07T20:11:00+00:00")
    r = _care(pid, channel="other", owner_ref="123", text="Ссылка")
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_DUPLICATE_TEXT", r.text
    r = _care(pid, channel="other", owner_ref="4513", text="Ссылка")
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_DUPLICATE_TEXT", r.text
    assert _patch(first.json()["contact_event_id"], state="sent").status_code == 200
    assert _sent_of(pg, "123") == "1"
    assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_client_care_cap_is_not_bypassed_by_expiry(people: dict[str, str], pg: PgCluster,
                                                    clock: Any) -> None:
    """Unreported reservations past their TTL still use the daily cap, so
    late PATCHes cannot add up to more than client_care_per_day sends."""
    pid = people["gleb"]
    events = []
    for n, at in enumerate(("20:00", "20:11", "20:22")):
        clock(f"2026-11-07T{at}:00+00:00")
        r = _care(pid, channel="other", text=f"care {n}")
        assert r.status_code == 201, r.text
        events.append(r.json()["contact_event_id"])
    clock("2026-11-07T20:33:00+00:00")
    r = _care(pid, channel="other", text="care 3")
    assert r.status_code == 429 and _code(r) == "CLIENT_CARE_CAP", r.text
    for ev in events:
        assert _patch(ev, state="sent").status_code == 200
    assert pg.value("select count(*) from crm_contact_permits "
                    "where rule = 'client_care' and state in ('sent', 'confirmed')") == "3"


def test_client_care_cap_counts_every_order_and_a_late_sent_is_accepted(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """What the MCP texts and the sales skill promise: a late PATCH sent passes
    even when the same order has another send, and the cap is the person's, not
    the order's."""
    pid = people["gleb"]
    clock(_NIGHT)
    first = _care(pid, channel="other", owner_ref="1", text="care 1")
    assert first.status_code == 201, first.text
    clock("2026-11-07T20:11:00+00:00")
    second = _care(pid, channel="other", owner_ref="1", text="care 2")
    assert second.status_code == 201, second.text
    assert _patch(second.json()["contact_event_id"], state="sent").status_code == 200
    late = _patch(first.json()["contact_event_id"], state="sent")
    assert late.status_code == 200, late.text
    assert _sent_of(pg, "1") == "2"
    third = _care(pid, channel="other", owner_ref="2", text="care 3")
    assert third.status_code == 201, third.text
    assert _patch(third.json()["contact_event_id"], state="sent").status_code == 200
    r = _care(pid, channel="other", owner_ref="3", text="care 4")
    assert r.status_code == 429 and _code(r) == "CLIENT_CARE_CAP", r.text


def test_client_care_failed_reservation_allows_a_retry(people: dict[str, str],
                                                       pg: PgCluster, clock: Any) -> None:
    """The way to retry an unreported reservation: PATCH failed, then reserve
    again; the old permit can no longer be reported sent."""
    pid = people["gleb"]
    clock(_NIGHT)
    first = _care(pid, channel="other", owner_ref="123", text="Ссылка")
    assert first.status_code == 201, first.text
    clock("2026-11-07T20:11:00+00:00")
    assert _patch(first.json()["contact_event_id"], state="failed").status_code == 200
    retry = _care(pid, channel="other", owner_ref="123", text="Ссылка")
    assert retry.status_code == 201, retry.text
    assert _patch(retry.json()["contact_event_id"], state="sent").status_code == 200
    late = _patch(first.json()["contact_event_id"], state="sent")
    assert late.status_code == 409 and _code(late) == "CONTACT_EVENT_CLOSED", late.text
    assert _sent_of(pg, "123") == "1"


def test_client_care_late_patch_accepts_another_message_on_the_same_order(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """A late PATCH still records the original send after a different message."""
    pid = people["gleb"]
    clock(_NIGHT)
    first = _care(pid, channel="other", owner_ref="123", text="Ссылка")
    assert first.status_code == 201, first.text
    clock("2026-11-07T20:11:00+00:00")
    second = _care(pid, channel="other", owner_ref="123", text="Файлы")
    assert second.status_code == 201, second.text
    assert _patch(second.json()["contact_event_id"], state="sent").status_code == 200
    late = _patch(first.json()["contact_event_id"], state="sent")
    assert late.status_code == 200, late.text
    assert _sent_of(pg, "123") == "2"


@pytest.mark.parametrize("facts_sql", ["'{}'::jsonb", "null::jsonb"])
@pytest.mark.parametrize("evidence", [None, {"msg_id": 7, "chat_tg_id": fx.TG_ANNA}])
def test_client_care_sql_refuses_missing_facts(
        people: dict[str, str], pg: PgCluster, facts_sql: str,
        evidence: dict[str, int] | None) -> None:
    """An absent status, coverage and evidence must fail closed for a non-buyer."""
    payload: dict[str, Any] = {
        "channel": "founder_dm", "purpose": "client_care", "text_sha256": _sha("a"),
        "owner_ref_sha256": _sha("o"),
    }
    if evidence is not None:
        payload["evidence"] = evidence
    req = json.dumps(payload)
    ctx = json.dumps({"actor": "k", "actor_kind": "agent", "key_name": "k",
                      "now": "2026-11-07T20:00:00+00:00"})
    out = _q(pg, f"select crm_reserve_contact('{people['anna']}', '{req}', {facts_sql}, '{ctx}')")
    assert (out["http"], out["error"], out["details"]) == (
        409, "INBOUND_UNKNOWN", {"need": "seen_inbound_msg_id"}), out
    assert pg.value("select count(*) from crm_contact_permits") == "0"


@pytest.mark.parametrize(("evidence", "coverage", "code"), [
    ({"msg_id": 7}, "known", "NEVER_WROTE"),
    ({"chat_tg_id": fx.TG_ANNA, "msg_id": 7}, "known", "NEVER_WROTE"),
    ({"chat_tg_id": fx.TG_BORIS}, "unknown", "INBOUND_UNKNOWN"),
    ({"chat_tg_id": "invalid", "msg_id": 7}, "known", "NEVER_WROTE"),
    ({"chat_tg_id": fx.TG_BORIS, "msg_id": 1 << 53}, "known", "NEVER_WROTE"),
], ids=["missing-chat", "foreign-chat", "missing-message", "malformed-chat", "oversized-message"])
def test_client_care_sql_rejects_invalid_evidence(
        people: dict[str, str], pg: PgCluster, evidence: dict[str, Any],
        coverage: str, code: str) -> None:
    req = json.dumps({
        "channel": "founder_dm", "purpose": "client_care", "text_sha256": "a" * 64,
        "owner_ref_sha256": "b" * 64, "evidence": evidence,
    })
    facts = json.dumps({"status": "open", "coverage": coverage, "evidence_archive_max": 0})
    ctx = json.dumps({"actor": "qa", "actor_kind": "agent", "key_name": "qa"})
    out = _q(pg, f"select crm_reserve_contact('{people['boris']}', '{req}', '{facts}', '{ctx}')")
    assert (out["http"], out["error"]) == (409, code), out
    assert pg.value("select count(*) from crm_contact_permits") == "0"


@pytest.mark.parametrize("fact", [{}, {"tg_has_archived_lead_message": None}], ids=["missing", "null"])
def test_client_care_sql_requires_archive_proof_with_incomplete_coverage(
        people: dict[str, str], pg: PgCluster, fact: dict[str, Any]) -> None:
    req = json.dumps({
        "channel": "founder_dm", "purpose": "client_care", "text_sha256": _sha("a"),
        "owner_ref_sha256": _sha("o"),
    })
    facts = json.dumps({"status": "open", "coverage": "unknown",
                        "tg_last_inbound_at": "2026-11-19T10:03:00+03:00", **fact})
    ctx = json.dumps({"actor": "qa", "actor_kind": "agent", "key_name": "qa"})
    out = _q(pg, f"select crm_reserve_contact('{people['boris']}', '{req}', '{facts}', '{ctx}')")
    assert (out["http"], out["error"]) == (409, "INBOUND_UNKNOWN"), out
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_debts_and_model_without_the_client_care_column(people: dict[str, str],
                                                        pg: PgCluster) -> None:
    """A schema without the policy column still serves /debts and
    /model; the cap reads as its default."""
    pg.sql("alter table crm_policy drop column client_care_per_day")
    try:
        m = client.get(f"{_BASE}/model", headers=_h(idem=None))
        assert m.status_code == 200, m.text
        assert m.json()["contact"]["client_care_per_day"] == 3
        d = client.get(f"{_BASE}/debts", headers=_h(idem=None))
        assert d.status_code == 200, d.text
    finally:
        pg.sql("alter table crm_policy add column client_care_per_day int not null "
               "default 3 check (client_care_per_day between 1 and 20)")


@pytest.mark.parametrize("variant", ["MSG-1", " msg-1 ", "msg-1​", " Msg-1"])
def test_client_care_owner_ref_is_normalised(people: dict[str, str], pg: PgCluster,
                                             clock: Any, variant: str) -> None:
    """case, outer / inner whitespace and invisible characters do not
    make a new reference."""
    pid = people["gleb"]
    clock(_NIGHT)
    r = _care(pid, owner_ref="msg-1")
    assert r.status_code == 201, r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    clock("2026-11-07T20:30:00+00:00")
    r = _care(pid, owner_ref=variant, text="Другой текст")
    assert r.status_code == 201, r.text
    assert _q(pg, "select json_agg(owner_ref_sha256) from crm_contact_permits") == [
        _sha("msg-1"), _sha("msg-1"),
    ]


def test_client_care_owner_ref_inner_whitespace_collapses(people: dict[str, str],
                                                          pg: PgCluster, clock: Any) -> None:
    clock(_NIGHT)
    r = _care(people["gleb"], owner_ref="msg  \t 1")
    assert r.status_code == 201, r.text
    assert pg.value("select owner_ref_sha256 from crm_contact_permits") == _sha("msg 1")


@pytest.mark.parametrize("blank", ["", "   ", "​", "​‍﻿", " ⁠ "])
def test_client_care_blank_owner_ref_is_400(people: dict[str, str], pg: PgCluster,
                                            clock: Any, blank: str) -> None:
    """No visible character → 400, nothing reserved."""
    clock(_NIGHT)
    r = _care(people["gleb"], owner_ref=blank)
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert "owner_ref" in json.dumps(r.json()["error"].get("details"))
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_client_care_with_override_is_400(people: dict[str, str], pg: PgCluster,
                                          clock: Any) -> None:
    """client_care never goes with override (crm:founder key too)."""
    clock(_NIGHT)
    for key in (_AGENT, _OWNER):
        r = _care(people["gleb"], key=key, override=True, override_reason="срочно")
        assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
        assert "override" in json.dumps(r.json()["error"].get("details"))
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def _split_at_commit(path: Any) -> tuple[list[str], str]:
    """(the statements of the transaction, the text after its commit)."""
    text = path.read_text().lower()
    head, _, tail = text.partition("\ncommit;\n")
    lines = [ln for ln in head.splitlines() if not ln.lstrip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";")], tail


def test_reserve_never_reads_the_accompaniment_chat(people: dict[str, str], clock: Any,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """with CRM_ACCOMPANIMENT on and its read failing, the
    reservation answers as before (it never returns the card) and never calls
    it; the card itself is 503."""
    monkeypatch.setattr(settings, "crm_accompaniment", True)
    seen: list[str] = []
    real = db.crm_people_rpc

    async def fake(name: str, body: dict[str, Any], **kw: Any) -> Any:
        if name == "crm_accompaniment_of":
            seen.append(name)
            raise db.DatabaseRequestError("rpc failed", status=404, code="PGRST202")
        return await real(name, body, **kw)

    monkeypatch.setattr(db, "crm_people_rpc", fake)
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "reserved" and seen == []
    r = client.get(f"{_BASE}/persons/{people['anna']}", headers=_h(idem=None))
    assert r.status_code == 503 and _code(r) == "CRM_UNAVAILABLE"
    assert seen == ["crm_accompaniment_of"]
