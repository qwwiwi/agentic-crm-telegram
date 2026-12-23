"""A two-part turn with DECLARED media (text + voice note).

The reserve request may declare ``media`` for part 2 of a ``parts: 2`` turn
(``[{part: 2, kind: voice, duration_s, asset_sha256}]``). Such a
permit echoes ``media`` and ``parts_claimed`` (how many parts are claimed:
``cardinality(msg_ids)``), and its part 2 is ONLY the declared kind, within 2
minutes of part 1, once – by PATCH or by the DM archive. A permit WITHOUT
``media`` is today's (test_turn_parts pins it). ``GET /model`` exposes
``contact.turn_media`` – the agent holds every Step 1 until it is there.

Same cluster, cast and timeline as test_turn_parts (no personal data).
"""

from __future__ import annotations

import json
import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import crm_api, crm_contacts, crm_write, db
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster
from tests.test_contacts import (  # noqa: F401 – fixtures used by name
    _BASE, _code, _dm, _env, _h, _patch, _q, _reserve, app, clock, people,
)
from tests.test_turn_parts import (
    AT_RESERVE, AT_TEXT, AT_VOICE, AT_VOICE_LATE, MSG_TEXT, MSG_VOICE, TEXT_SHA, VOICE,
    VOICE_TRANSCRIBED, _archive, _kinds, _permit, _text_item, _unlogged, _voice_item,
)

MEDIA = [{"part": 2, "kind": "voice", "duration_s": 41, "asset_sha256": "a" * 64}]
# Permit body keys without media.
PLAIN_KEYS = {"permit_id", "contact_event_id", "person_id", "state", "purpose", "channel",
              "parts", "expires_at", "sent_at", "confirmed_at", "chat_tg_id", "msg_ids",
              "rule", "warnings", "policy"}


def _reserve_media(pid: str, **body: Any) -> int:
    r = _reserve(pid, text_sha256=TEXT_SHA, parts=2, media=MEDIA, **body)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    return int(r.json()["contact_event_id"])


def _hand_item(msg_id: int = MSG_VOICE, at: str = AT_VOICE) -> dict[str, Any]:
    """A plain text the owner typed by hand (not the declared voice)."""
    return {"chat_tg_id": fx.TG_ANNA, "msg_id": msg_id, "author": "founder",
            "text": "Ок, жду ответа", "sent_at": at}


# ── capability ───────────────────────────────────────────────────────────────

def test_model_contact_descriptor_exposes_turn_media(people: dict[str, str]) -> None:
    m = TestClient(app).get(f"{_BASE}/model", headers=_h(idem=None)).json()
    assert m["contact"]["turn_media"] == ["voice"]
    assert "turn_media" not in m  # inside contact only: where the agent reads it


# ── reserve ──────────────────────────────────────────────────────────────────

def test_reserve_with_media_echoes_it_and_stores_it(people: dict[str, str], pg: PgCluster,
                                                    clock: Any) -> None:
    clock(AT_RESERVE)
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, parts=2, media=MEDIA)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["rule"], body["parts"], body["media"], body["parts_claimed"]) == (
        "reply", 2, MEDIA, 0)
    assert set(body) == PLAIN_KEYS | {"media", "parts_claimed"}
    assert _permit(pg)["media"] == MEDIA
    ev = _q(pg, f"select payload from crm_events where id = {body['contact_event_id']}")
    assert ev["media"] == MEDIA and ev["parts"] == 2


def test_reserve_without_media_has_todays_body(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock(AT_RESERVE)
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, parts=2)
    assert r.status_code == 201 and set(r.json()) == PLAIN_KEYS, r.text
    assert _permit(pg)["media"] is None
    ev = _q(pg, f"select payload from crm_events where id = {r.json()['contact_event_id']}")
    assert "media" not in ev


@pytest.mark.parametrize(("body", "loc"), [
    ({"parts": 1, "media": MEDIA}, "media"),
    ({"parts": 2, "media": []}, "media"),
    ({"parts": 2, "media": MEDIA + MEDIA}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "part": 1}]}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "kind": "photo"}]}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "duration_s": 0}]}, "media"),
    # A number only (a fractional one too), never a bool or a string.
    ({"parts": 2, "media": [{**MEDIA[0], "duration_s": True}]}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "duration_s": "41"}]}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "duration_s": 3600.2}]}, "media"),
    ({"parts": 2, "media": [{**MEDIA[0], "asset_sha256": "x"}]}, "media"),
    # An unknown key: the error never names it (the client's input).
    ({"parts": 2, "media": [{**MEDIA[0], "path": "/srv/x.ogg"}]}, "extra_forbidden"),
    ({"parts": 2, "media": MEDIA, "purpose": "client_care", "owner_ref": "m1"}, "media"),
    ({"parts": 2, "media": MEDIA, "channel": "crm_bot"}, "media"),
])
def test_reserve_bad_media_is_400(people: dict[str, str], pg: PgCluster, clock: Any,
                                  body: dict[str, Any], loc: str) -> None:
    clock(AT_RESERVE)
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, **body)
    assert r.status_code == 400 and _code(r) == "VALIDATION_ERROR", r.text
    assert loc in r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_sql_refuses_bad_media_without_the_backend(people: dict[str, str],
                                                   pg: PgCluster) -> None:
    """Defense in depth: the RPC itself refuses a media of a 1-part turn."""
    req = ('{"channel": "founder_dm", "purpose": "reply", "text_sha256": "' + TEXT_SHA
           + '", "parts": 1, "media": [{"part": 2, "kind": "voice"}]}')
    out = pg.sql(f"select crm_reserve_contact('{people['anna']}', '{req}', '{{}}', "
                 "'{\"key_name\": \"x\"}')", check=False)
    assert out.returncode != 0 and "bad arguments" in out.stderr


def test_parallel_media_reservations_one_passes(people: dict[str, str], pg: PgCluster,
                                                clock: Any) -> None:
    """Race: four reserve calls with media for one person at once → one permit."""
    clock(AT_RESERVE)
    pid = people["anna"]
    results: list[int] = []
    lock = threading.Lock()
    gate = threading.Barrier(4)

    def call() -> None:
        own = TestClient(app, raise_server_exceptions=False)
        gate.wait()
        r = own.post(f"{_BASE}/persons/{pid}/contact-events",
                     json={"channel": "founder_dm", "purpose": "reply", "parts": 2,
                           "text_sha256": TEXT_SHA, "media": MEDIA}, headers=_h())
        with lock:
            results.append(r.status_code)

    threads = [threading.Thread(target=call) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [201, 409, 409, 409], results
    assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_lost_reserve_response_retry_answers_the_same_permit(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The agent lost the 201 and retries with the same Idempotency-Key: the
    same permit (media included), never a second one; another media under the
    same key is a reuse."""
    clock(AT_RESERVE)
    idem = str(uuid.uuid4())
    first = _reserve(people["anna"], idem=idem, text_sha256=TEXT_SHA, parts=2, media=MEDIA)
    assert first.status_code == 201, first.text
    clock(AT_TEXT)
    again = _reserve(people["anna"], idem=idem, text_sha256=TEXT_SHA, parts=2, media=MEDIA)
    assert again.status_code == 201 and again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    other = [{**MEDIA[0], "duration_s": 12}]
    r = _reserve(people["anna"], idem=idem, text_sha256=TEXT_SHA, parts=2, media=other)
    assert r.status_code == 422 and _code(r) == "IDEMPOTENCY_KEY_REUSED", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "1"


# ── PATCH (finish) ───────────────────────────────────────────────────────────

def test_patch_text_only_reports_parts_claimed_one(people: dict[str, str], pg: PgCluster,
                                                   clock: Any) -> None:
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT])
    assert r.status_code == 200, r.text
    assert (r.json()["parts"], r.json()["parts_claimed"], r.json()["media"]) == (2, 1, MEDIA)
    # The archive adds the declared voice: parts_claimed 2.
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []


def test_patch_text_and_voice_archived_is_parts_claimed_two(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    _archive(pg, _text_item(), _voice_item(text=VOICE_TRANSCRIBED))
    # The archive already claimed both: the PATCH is a no-op with the count.
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert r.json()["parts_claimed"] == 2


def test_patch_archived_part_two_of_the_wrong_kind_is_refused(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The archive holds msg 11 as a plain text (typed by hand): the PATCH that
    names it as part 2 of a voice permit is refused, the permit stays open,
    the PATCH of the text alone then works."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    _archive(pg, _hand_item())  # archived first (no text yet): an unlogged debt
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", r.text
    assert r.json()["error"]["details"]["reason"] == "not_declared_media"
    assert _permit(pg)["state"] == "reserved"
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT])
    assert r.status_code == 200 and r.json()["parts_claimed"] == 1, r.text


def test_patch_archived_voice_after_the_turn_limit_is_refused(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    _archive(pg, _text_item(), _voice_item(at=AT_VOICE_LATE))
    assert _unlogged(pg) == [MSG_VOICE]
    # The text confirmed by hash already: the closed-state answer comes first
    # (today's contract), the late voice stays a debt.
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert _permit(pg)["msg_ids"] == [MSG_TEXT]
    assert _unlogged(pg) == [MSG_VOICE]


def test_patch_before_archive_voice_late_is_refused_when_both_archived(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Both parts archived before the PATCH but the permit open (the text hash
    differs: the agent edited it): the late part 2 is refused by its time."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    other_text = {**_text_item(), "text": "Другой текст ответа"}
    _archive(pg, other_text, _voice_item(at=AT_VOICE_LATE))
    assert _permit(pg)["state"] == "reserved"
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", r.text
    assert r.json()["error"]["details"]["reason"] == "outside_turn"


def test_patch_claim_before_archive_of_a_non_voice_is_dropped_by_the_archive(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """PATCH [text, 11] before the archive; 11 turns out to be a plain text:
    the archive takes it off the permit (an unlogged debt), the text stays."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200 and r.json()["parts_claimed"] == 2, r.text
    _archive(pg, _text_item(), _hand_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT])
    assert _unlogged(pg) == [MSG_VOICE]
    assert "contact_part_dropped" not in _kinds(pg, people["anna"])  # no new journal kind


def test_patch_replay_changes_nothing(people: dict[str, str], pg: PgCluster,
                                      clock: Any) -> None:
    """Replay of a claim: the same PATCH again (new key) is changed:false, the
    same key answers the stored response."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    headers = _h()
    body = {"state": "sent", "chat_tg_id": fx.TG_ANNA, "msg_ids": [MSG_TEXT, MSG_VOICE]}
    c = TestClient(app)
    first = c.patch(f"{_BASE}/contact-events/{eid}", json=body, headers=headers)
    assert first.status_code == 200 and first.json()["changed"] is True, first.text
    again = c.patch(f"{_BASE}/contact-events/{eid}", json=body, headers=headers)
    assert again.status_code == 200 and again.json() == first.json()
    r = _patch(eid, **body)
    assert r.status_code == 200 and r.json()["changed"] is False
    assert _permit(pg)["msg_ids"] == [MSG_TEXT, MSG_VOICE]


# ── the DM archive (reconcile) ───────────────────────────────────────────────

def test_hand_typed_message_is_not_part_two_of_a_voice_permit(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Narrowed claim: a plain text within 2 minutes is an unlogged outbound,
    the declared voice after it is still part 2."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    _archive(pg, _text_item(), _hand_item(msg_id=MSG_VOICE, at=AT_VOICE))
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT])
    assert _unlogged(pg) == [MSG_VOICE]
    _archive(pg, {**_voice_item(at="2026-11-07T00:01:10+00:00"), "msg_id": 12})
    assert _permit(pg)["msg_ids"] == [MSG_TEXT, 12]
    assert _unlogged(pg) == [MSG_VOICE]


def test_voice_after_the_turn_limit_is_not_part_two(people: dict[str, str], pg: PgCluster,
                                                     clock: Any) -> None:
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    _archive(pg, _text_item(), _voice_item(at=AT_VOICE_LATE))
    assert _permit(pg)["msg_ids"] == [MSG_TEXT]
    assert _unlogged(pg) == [MSG_VOICE]


def test_part_two_is_claimed_only_once(people: dict[str, str], pg: PgCluster,
                                       clock: Any) -> None:
    """The same batch again changes nothing; a second voice within 2 minutes is
    not a third part (an unlogged outbound)."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    _archive(pg, _text_item(), _voice_item())
    before = _kinds(pg, people["anna"])
    _archive(pg, _text_item(), _voice_item())
    assert _kinds(pg, people["anna"]) == before
    _archive(pg, {**_voice_item(at="2026-11-07T00:01:00+00:00"), "msg_id": 12})
    assert _permit(pg)["msg_ids"] == [MSG_TEXT, MSG_VOICE]
    assert _unlogged(pg) == [12]


def test_voice_after_the_permit_expiry_but_within_the_turn_is_part_two(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """No PATCH (the agent died after both sends), the archive read after the
    reservation's expiry: the text by hash, the voice 30 s later as part 2 –
    the turn limit runs from part 1, not from the permit's TTL."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    clock("2026-11-07T00:30:00+00:00")
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []


def test_crash_between_part_one_and_part_two(people: dict[str, str], pg: PgCluster,
                                             clock: Any) -> None:
    """The agent died after the text, no voice and no PATCH: the permit expires;
    the archive confirms the text by hash with parts_claimed 1 of 2 (the
    journal says the voice never came); no debt. A voice sent by hand later
    than 2 minutes is a turn of its own (a debt)."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    clock("2026-11-07T00:30:00+00:00")  # past the reservation's expiry
    _archive(pg, _text_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT])
    assert _unlogged(pg) == []
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT])
    assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert (r.json()["parts"], r.json()["parts_claimed"]) == (2, 1)
    _archive(pg, _voice_item(at="2026-11-07T00:29:00+00:00"))
    assert _unlogged(pg) == [MSG_VOICE]


def test_crash_before_any_part_the_reservation_stops_counting(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Nothing went out: the expired permit is reconciled past (cleanup) and
    shows parts_claimed 0."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    clock("2026-11-07T01:00:00+00:00")
    _archive(pg, {"chat_tg_id": fx.TG_ANNA, "msg_id": 20, "author": "lead",
                  "text": "Алло?", "sent_at": "2026-11-07T00:59:00+00:00"})
    p = _permit(pg)
    assert (p["state"], p["msg_ids"], p["reconciled_at"] is not None) == ("expired", [], True)
    out = _q(pg, "select crm_permit_json(p) from crm_contact_permits p")
    assert out["parts_claimed"] == 0 and out["media"] == MEDIA


# ── migration ────────────────────────────────────────────────────────────────


# ── regressions: the stored archive row is the only judge ────

def _old_backend_reconcile(pg: PgCluster, *items: dict[str, Any]) -> None:
    """The archive as a backend WITHOUT media kinds stores and reconciles it
    (the rolled-back backend: no media_kind in the messages)."""
    for i in items:
        _dm(pg, i["chat_tg_id"], i["msg_id"], i["author"], i["text"], i["sent_at"])
    msgs = [{"chat_tg_id": i["chat_tg_id"], "msg_id": i["msg_id"], "author": i["author"],
             "sent_at": i["sent_at"], "text_sha256": crm_contacts.text_sha256(i["text"])}
            for i in items]
    pg.sql(f"select crm_reconcile('{json.dumps(msgs)}'::jsonb, "
           f"'{{\"now\": \"{items[-1]['sent_at']}\"}}'::jsonb)")


def test_a1_late_voice_archived_before_the_text_is_dropped_when_the_text_arrives(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The reversed batches: the late voice is archived first, the PATCH
    [text, voice] passes (part 1 not archived: its time cannot be judged), the
    text arriving later re-judges the pair – the voice is taken off the permit
    and its debt reopens; the turn's time is the text's."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    _archive(pg, _voice_item(at=AT_VOICE_LATE))
    assert _unlogged(pg) == [MSG_VOICE]
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200, r.text
    _archive(pg, _text_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT]), p
    assert str(p["sent_at"]).startswith("2026-11-07T00:00:20"), p["sent_at"]
    assert _unlogged(pg) == [MSG_VOICE]


def test_a2_backend_without_kinds_cannot_make_a_plain_text_part_two(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The backend rolled back (no media kinds sent): the archived plain
    text is still not part 2 of a voice permit – the kind is the stored row's."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    _archive(pg, _text_item())
    assert _permit(pg)["state"] == "confirmed"
    _old_backend_reconcile(pg, _hand_item())
    assert _permit(pg)["msg_ids"] == [MSG_TEXT]
    assert _unlogged(pg) == [MSG_VOICE]


def test_a2_patch_without_kinds_is_judged_by_the_stored_row(
        people: dict[str, str], pg: PgCluster, clock: Any,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The PATCH of a backend that sends no msg_media: the archived plain
    text is refused as part 2 all the same."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])
    _archive(pg, _hand_item())
    real = crm_write._rpc

    async def no_kinds(fn: str, args: dict[str, Any]) -> Any:
        if fn == "crm_finish_contact":
            args = {**args, "p_req": {k: v for k, v in args["p_req"].items()
                                      if k != "msg_media"}}
        return await real(fn, args)

    monkeypatch.setattr(crm_write, "_rpc", no_kinds)
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["reason"] == "not_declared_media"


def test_replay_cannot_turn_a_stored_plain_text_into_the_voice(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Msg 11 is stored as a plain text; a replay of 11 with a voice marker
    is ignored by the immutable insert and must not be claimed as part 2."""
    clock(AT_RESERVE)
    _reserve_media(people["anna"])
    _archive(pg, _text_item(), _hand_item())
    assert (_permit(pg)["msg_ids"], _unlogged(pg)) == ([MSG_TEXT], [MSG_VOICE])
    _archive(pg, _voice_item())
    assert pg.value(f"select text from crm_dm_messages where msg_id = {MSG_VOICE}") \
        == _hand_item()["text"]
    assert _permit(pg)["msg_ids"] == [MSG_TEXT]
    assert _unlogged(pg) == [MSG_VOICE]


@pytest.mark.parametrize("text,kind", [
    ("[голосовое 0:41]", "media"), ("[Голосовое 1:05] Расшифровка: да", None),
    ("  [ГОЛОСОВОЕ]", "media"), ("[голосовое 0:41", "media"), ("голосовое 0:41", None),
    ("[кружок 0:12]", "media"), ("Ок, жду ответа", None), ("Ок", "media"),
    ("x [голосовое 0:41]", "media"), ("[голосовое 1234:00]", "media")])
def test_sql_voice_parse_matches_the_backend(pg: PgCluster, text: str,
                                                 kind: str | None) -> None:
    """The SQL reads the kind of the stored row itself: the same voice / not
    voice answer as the backend's parse_media."""
    parsed = crm_api.parse_media(text, kind)
    want = "voice" if parsed and parsed["type"] == "voice" else "not voice"
    lit = "null" if kind is None else f"'{kind}'"
    got = pg.value(f"select case when crm_dm_kind($t${text}$t$, {lit}) = 'voice' "
                   "then 'voice' else 'not voice' end")
    assert got == want


def test_n1_patch_racing_the_archive_insert_is_not_refused(
        people: dict[str, str], pg: PgCluster, clock: Any,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The backend read the archive before the voice's batch committed (no
    kind for it), the SQL then sees the row: a correct voice is not refused;
    the batch's reconciliation confirms both parts."""
    clock(AT_RESERVE)
    eid = _reserve_media(people["anna"])

    async def stale(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    real = db.crm_dm_messages
    monkeypatch.setattr(db, "crm_dm_messages", stale)
    _dm(pg, fx.TG_ANNA, MSG_VOICE, "founder", VOICE, AT_VOICE)
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200, r.text
    assert r.json()["parts_claimed"] == 2
    monkeypatch.setattr(db, "crm_dm_messages", real)
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE]), p
    assert _unlogged(pg) == []


@pytest.mark.parametrize("sent,stored", [(41.3, 41), (41.5, 42), (0.4, 1), (41, 41)])
def test_n3_fractional_duration_is_accepted_as_whole_seconds(
        people: dict[str, str], pg: PgCluster, clock: Any, sent: float, stored: int) -> None:
    """The agent may pass the ogg duration as is (41.3): accepted, kept
    (audit only) as whole seconds, at least 1."""
    clock(AT_RESERVE)
    media = [{**MEDIA[0], "duration_s": sent}]
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, parts=2, media=media)
    assert r.status_code == 201, r.text
    assert r.json()["media"][0]["duration_s"] == stored
    assert _permit(pg)["media"][0]["duration_s"] == stored




