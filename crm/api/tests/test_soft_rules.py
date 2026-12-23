""" «Soft rules» of the contact permit.

A key with ``crm:founder`` (never an agent's – the human-supervised
founder-DM operator) reserves in SOFT mode: TOO_SOON, FOLLOWUP_LIMIT,
OUTSIDE_WINDOW, DAILY_CAP, STALE_VIEW, INBOUND_UNKNOWN, INBOUND_NOT_NEW and
PERSON_POSTPONED become warnings – 201 with ``send_allowed: true``, ``warnings:
[{code, message, next_allowed_at?}]``, the permit and its event ALWAYS written,
the overridden rules stored (``overridden_rules``). NEVER_WROTE, PERSON_CLOSED,
PERSON_BOUGHT_NO_OUTREACH, CONTACT_BLOCKED and every CLIENT_CARE_* stay hard;
a key-wide ceiling of distinct persons stays hard (Telegram spam risk). Every
other key (an agent's) is STRICT: today's refusals, byte for byte – the strict
tests of test_contacts run untouched for that.

Same cluster, cast and timeline as test_contacts (no personal data).
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import crm_contacts
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster
from tests.test_contacts import (  # noqa: F401 – fixtures used by name
    TG_ZOYA, _BASE, _OWNER, _anna_answered, _anna_debt, _at, _care, _code, _dm, _env, _h, _kira,
    _patch, _q, _reserve, _sha, _zoya, app, clock, people,
)
from tests.test_turn_parts import _archive, _unlogged

REASON = "слово владельца"


def _soft(pid: str, **body: Any) -> Any:
    return _reserve(pid, key=_OWNER, **body)


def _codes(r: Any) -> list[str]:
    return [w["code"] for w in r.json()["warnings"]]


def _event(pg: PgCluster, event_id: int) -> dict[str, Any]:
    return _q(pg, f"select payload from crm_events where id = {event_id}")


def _permit_row(pg: PgCluster, permit_id: str) -> dict[str, Any]:
    return _q(pg, f"select row_to_json(p) from crm_contact_permits p where id = '{permit_id}'")


# ── the acceptance case ─────────────────────────────────────────────────────

def test_acceptance_reply_one_minute_after_ours_is_201_with_too_soon(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Our reply went at 03:00 MSK, the founder adds one more a
    minute later – 201, send_allowed, TOO_SOON (and the other fired rules, in
    check order) as warnings, the event and the permit written. The soft key
    names the chat with its fresh view (seen_last_msg_id: our latest archived
    message is 2) – mandatory with chat_tg_id in soft mode."""
    view = {"chat_tg_id": fx.TG_ANNA, "seen_last_msg_id": 2}
    clock("2026-11-07T00:00:00+00:00")
    first = _soft(people["anna"], **view)
    assert first.status_code == 201 and first.json()["rule"] == "reply", first.text
    assert first.json()["warnings"] == [] and first.json()["send_allowed"] is True
    clock("2026-11-07T00:01:00+00:00")
    # The same second message with an agent key (strict) is today's refusal.
    r = _reserve(people["anna"], text_sha256=_sha("и ещё"))
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    r = _soft(people["anna"], text_sha256=_sha("и ещё"), override_reason=REASON, **view)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["send_allowed"] is True and body["state"] == "reserved"
    assert body["policy"]["mode"] == "soft"
    assert _codes(r) == ["TOO_SOON", "OUTSIDE_WINDOW", "DAILY_CAP"]
    too_soon = body["warnings"][0]
    assert too_soon["message"] and _at(too_soon["next_allowed_at"]) == _at(
        "2026-11-08T07:00:00+00:00")  # 24 h after ours → 03:00 MSK → the window's 10:00
    assert body["overridden_rules"] == ["TOO_SOON", "OUTSIDE_WINDOW", "DAILY_CAP"]
    assert body["override_reason"] == REASON
    assert pg.value("select count(*) from crm_contact_permits") == "2"
    ev = _event(pg, body["contact_event_id"])
    assert ev["mode"] == "soft" and ev["overridden_rules"] == body["overridden_rules"]
    assert ev["override_reason"] == REASON
    row = _permit_row(pg, body["permit_id"])
    assert row["overridden_rules"] == body["overridden_rules"]
    assert row["override_reason"] == REASON


def test_strict_201_reports_strict_mode_and_keeps_its_keys(people: dict[str, str],
                                                           clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"])
    assert r.status_code == 201 and r.json()["policy"]["mode"] == "strict", r.text
    assert "send_allowed" not in r.json() and "overridden_rules" not in r.json()


# ── each softened rule: soft → 201 + warning (strict: test_contacts) ──

def test_soft_followup_limit(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and _patch(r.json()["contact_event_id"],
                                           state="sent").status_code == 200
    clock("2026-11-09T11:00:00+00:00")
    assert _code(_reserve(people["anna"], purpose="followup")) == "FOLLOWUP_LIMIT"
    r = _soft(people["anna"], purpose="followup", override_reason=REASON)
    assert r.status_code == 201 and _codes(r)[0] == "FOLLOWUP_LIMIT", r.text
    assert r.json()["rule"] == "followup"


def test_soft_too_soon(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T09:00:00+00:00")  # 12:00 MSK, 22.5 h after our answer
    r = _soft(people["anna"], purpose="followup", override_reason=REASON)
    assert r.status_code == 201, r.text
    assert _codes(r) == ["TOO_SOON", "DAILY_CAP"]
    assert _at(r.json()["warnings"][0]["next_allowed_at"]) == _at("2026-11-07T10:30:00+00:00")


def test_soft_outside_window(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T16:00:00+00:00")  # 19:00 MSK
    r = _soft(people["anna"], purpose="followup", override_reason=REASON)
    assert r.status_code == 201 and _codes(r) == ["OUTSIDE_WINDOW"], r.text
    assert _at(r.json()["warnings"][0]["next_allowed_at"]) == _at("2026-11-08T07:00:00+00:00")
    # The permit is usable: not clipped to an already closed window.
    assert _at(r.json()["expires_at"]) == _at("2026-11-07T16:10:00+00:00")


def _owner_followup_to(pg: PgCluster, pid: str, at: str = "2026-11-07T08:00:00Z") -> None:
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, created_at, expires_at, sent_at) values "
           f"('{pid}', 'owner-screen', 'followup', 'followup', 'founder_dm', '{_sha('y')}', "
           f"'sent', '{at}', '{at}'::timestamptz + interval '10 minutes', '{at}')")


def test_soft_daily_cap_of_the_key(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pg.sql("update crm_policy set key_followups_per_day = 1")
    _owner_followup_to(pg, people["ira"])
    r = _soft(people["anna"], purpose="followup", override_reason=REASON)
    assert r.status_code == 201 and _codes(r) == ["DAILY_CAP"], r.text
    assert r.json()["warnings"][0]["next_allowed_at"]


def test_soft_key_ceiling_of_distinct_persons_stays_hard(people: dict[str, str],
                                                         pg: PgCluster, clock: Any) -> None:
    """The Telegram spam risk: many people written to by one account. Soft mode
    keeps a HARD ceiling of distinct persons a key follows up per 24 h; a person
    already among them (a live dialogue) is never stopped by it."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pg.sql("update crm_policy set soft_key_persons_per_day = 1")
    _owner_followup_to(pg, people["anna"])
    for n in range(3):
        r = _soft(people["anna"], purpose="followup", text_sha256=_sha(f"anna-{n}"),
                  override_reason=REASON)
        assert r.status_code == 201, r.text
    kira = _kira(pg)
    r = _soft(kira, purpose="followup", override_reason=REASON)
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    details = r.json()["error"]["details"]
    assert details["scope"] == "key_ceiling" and details["ceiling"] == 1
    # The person's latest follow-up of the key + 24 h, inside the window.
    assert _at(details["next_allowed_at"]) == _at("2026-11-08T11:00:00+00:00")
    assert int(r.headers["retry-after"]) == 24 * 3600
    assert pg.value("select count(*) from crm_contact_permits "
                    f"where person_id = '{kira}'") == "0"


def test_soft_stale_view_stays_hard(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """STALE_VIEW means the server knows the operator's picture of the
    chat is outdated – hard in soft mode too (with or without override)."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=1)
    assert r.status_code == 409 and _code(r) == "STALE_VIEW"
    for extra in ({}, {"override": True}):
        s = _soft(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=1,
                  override_reason=REASON, **extra)
        assert s.status_code == 409 and s.json() == r.json(), (extra, s.text)
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_second_answer_to_an_answered_inbound_is_refused(people: dict[str, str],
                                                               pg: PgCluster,
                                                               clock: Any) -> None:
    """scenario: the strict agent answered Anna's msg 3 (archived as msg
    4); the soft key saw the chat only up to msg 3 → STALE_VIEW, nothing written.
    Re-read (seen 4) → 201 with TOO_SOON as a warning (the acceptance case)."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("Ответ"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _archive(pg, {"chat_tg_id": fx.TG_ANNA, "msg_id": 4, "author": "founder",
                  "text": "Ответ", "sent_at": "2026-11-07T00:00:10+00:00"})
    clock("2026-11-07T00:05:00+00:00")
    s = _soft(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=3,
              text_sha256=_sha("второй ответ"), override_reason=REASON)
    assert s.status_code == 409 and _code(s) == "STALE_VIEW", s.text
    assert s.json()["error"]["details"] == {"chat_tg_id": fx.TG_ANNA, "msg_id": 4}
    assert pg.value("select count(*) from crm_contact_permits") == "1"
    s = _soft(people["anna"], chat_tg_id=fx.TG_ANNA, seen_last_msg_id=4,
              text_sha256=_sha("второй ответ"), override_reason=REASON)
    assert s.status_code == 201 and "TOO_SOON" in _codes(s), s.text
    assert s.json()["send_allowed"] is True


SEEN_LAST_MISSING = {"error": {
    "code": "VALIDATION_ERROR", "message": "Invalid request payload",
    "details": [{"type": "missing", "loc": ["body", "seen_last_msg_id"]}]}}


def test_soft_reservation_naming_a_chat_needs_seen_last_msg_id(people: dict[str, str],
                                                                pg: PgCluster,
                                                                clock: Any) -> None:
    """the same timeline (the strict agent answered, archived as msg 4)
    with a soft request that names the chat but omits seen_last_msg_id – the
    server cannot tell a stale view from a fresh one: 400, nothing written (with
    or without override). A strict key: no such rule (today's answer)."""
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], text_sha256=_sha("Ответ"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    assert _patch(r.json()["contact_event_id"], state="sent").status_code == 200
    _archive(pg, {"chat_tg_id": fx.TG_ANNA, "msg_id": 4, "author": "founder",
                  "text": "Ответ", "sent_at": "2026-11-07T00:00:10+00:00"})
    clock("2026-11-07T00:05:00+00:00")
    for extra in ({}, {"override": True}):
        s = _soft(people["anna"], chat_tg_id=fx.TG_ANNA, text_sha256=_sha("второй ответ"),
                  override_reason=REASON, **extra)
        assert s.status_code == 400 and s.json() == SEEN_LAST_MISSING, (extra, s.text)
    assert pg.value("select count(*) from crm_contact_permits") == "1"
    s = _reserve(people["anna"], chat_tg_id=fx.TG_ANNA, text_sha256=_sha("второй ответ"))
    assert s.status_code == 409 and _code(s) == "TOO_SOON", s.text


@pytest.mark.parametrize(("extra", "rule"), [({}, "reply"), ({"override": True}, "override")])
def test_soft_cited_archived_unanswered_inbound_is_not_refused(
        people: dict[str, str], pg: PgCluster, clock: Any, extra: dict[str, Any],
        rule: str) -> None:
    """Zoya's chat is not fully archived; her archived msg 7 is still
    unanswered and cited as seen_inbound_msg_id – a reply is owed, the view is
    not stale: 201 with or without override."""
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    s = _soft(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7, seen_last_msg_id=7,
              override_reason=REASON, **extra)
    assert s.status_code == 201 and s.json()["rule"] == rule, s.text


def test_soft_inbound_unknown_when_an_inbound_is_known(people: dict[str, str], pg: PgCluster,
                                                       clock: Any) -> None:
    """Kira: the chat is not archived, but her first-message stamp proves she
    wrote: the unknown coverage is a warning."""
    clock("2026-11-07T11:00:00+00:00")
    kira = _kira(pg)
    assert _code(_reserve(kira, purpose="followup")) == "INBOUND_UNKNOWN"
    r = _soft(kira, purpose="followup", override_reason=REASON)
    assert r.status_code == 201 and _codes(r) == ["INBOUND_UNKNOWN"], r.text


def test_soft_inbound_unknown_without_any_inbound_still_refuses(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Zoya / Vera: nothing proves they ever wrote – softening INBOUND_UNKNOWN
    here would silently pass NEVER_WROTE (an archive that could not be read is
    the same case): a hard refusal, no permit."""
    clock("2026-11-07T11:00:00+00:00")
    zoya = _zoya(pg)
    for pid in (zoya, people["vera"]):
        r = _soft(pid, override_reason=REASON)
        assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_inbound_not_new_stays_hard(people: dict[str, str], pg: PgCluster,
                                        clock: Any) -> None:
    """the cited inbound 7 was already answered by our msg 8 – hard in
    soft mode too (with or without override), the strict refusal byte for byte."""
    clock("2026-11-07T00:00:00+00:00")
    zoya = _zoya(pg)
    _dm(pg, TG_ZOYA, 7, "lead", "Здравствуйте", "2026-11-06T20:00:00+00:00")
    _dm(pg, TG_ZOYA, 8, "founder", "Добрый вечер", "2026-11-06T20:05:00+00:00")
    r = _reserve(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7)
    assert r.status_code == 409 and _code(r) == "INBOUND_NOT_NEW", r.text
    for extra in ({}, {"override": True}):
        s = _soft(zoya, chat_tg_id=TG_ZOYA, seen_inbound_msg_id=7, seen_last_msg_id=8,
                  override_reason=REASON, **extra)
        assert s.status_code == 409 and s.json() == r.json(), (extra, s.text)
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_person_postponed(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T11:00:00+00:00")
    _anna_answered(pg)
    pid = people["anna"]
    pg.sql("insert into crm_state (person_id, status, status_reason, status_until, "
           f"status_source, version) values ('{pid}', 'postponed', 'not_now', '2026-12-01', "
           "'agent', 1)")
    assert _code(_reserve(pid, purpose="followup")) == "PERSON_POSTPONED"
    r = _soft(pid, purpose="followup", override_reason=REASON)
    assert r.status_code == 201 and _codes(r) == ["PERSON_POSTPONED"], r.text


# ── hard rules stay hard in soft mode ────────────────────────────────────────

def test_soft_never_wrote_still_refuses(people: dict[str, str], pg: PgCluster,
                                        clock: Any) -> None:
    clock("2026-11-07T09:00:00+00:00")
    for purpose in ("reply", "followup", "first_touch"):
        r = _soft(people["boris"], purpose=purpose, override_reason=REASON)
        assert r.status_code == 409 and _code(r) == "NEVER_WROTE", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_person_closed_still_refuses(people: dict[str, str], pg: PgCluster,
                                          clock: Any) -> None:
    clock("2026-11-07T11:00:00+00:00")
    _anna_answered(pg)
    pid = people["anna"]
    for status in ("no_response", "declined"):
        pg.sql("delete from crm_state")
        pg.sql("insert into crm_state (person_id, status, status_reason, status_source, "
               f"version) values ('{pid}', '{status}', 'other', 'agent', 1)")
        r = _soft(pid, purpose="followup", override_reason=REASON)
        assert r.status_code == 409 and _code(r) == "PERSON_CLOSED", (status, r.text)
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_contact_blocked_still_refuses(people: dict[str, str], pg: PgCluster,
                                            clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    pid = people["anna"]
    pg.sql("insert into crm_dnc (person_id, channel, set_by) "
           f"values ('{pid}', 'founder_dm', 'founder')")
    r = _soft(pid, override_reason=REASON)
    assert r.status_code == 403 and _code(r) == "CONTACT_BLOCKED", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_bought_no_outreach_still_refuses(people: dict[str, str], pg: PgCluster,
                                               clock: Any) -> None:
    clock("2026-11-07T11:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 1, "lead", "Оплатил", "2026-11-05T10:00:00+00:00")
    _dm(pg, fx.TG_GLEB, 2, "founder", "Спасибо!", "2026-11-05T10:10:00+00:00")
    r = _soft(people["gleb"], purpose="followup", override_reason=REASON)
    assert r.status_code == 409 and _code(r) == "PERSON_BOUGHT_NO_OUTREACH", r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


def test_soft_client_care_rules_stay(people: dict[str, str], pg: PgCluster,
                                     clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _care(people["vera"], key=_OWNER)
    assert r.status_code == 409 and _code(r) == "INBOUND_UNKNOWN", r.text
    lead = _care(people["anna"], key=_OWNER)
    assert lead.status_code == 201 and lead.json()["warnings"] == [], lead.text
    assert "send_allowed" not in lead.json()
    first = _care(people["gleb"], key=_OWNER)
    assert first.status_code == 201, first.text
    r = _care(people["gleb"], key=_OWNER, owner_ref="owner-msg-2")
    assert r.status_code == 409 and _code(r) == "CLIENT_CARE_PENDING", r.text
    assert "send_allowed" not in first.json()


# ── override_reason ──────────────────────────────────────────────────────────

def test_override_reason_missing_is_a_warning_not_a_refusal(people: dict[str, str],
                                                            pg: PgCluster,
                                                            clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    assert _soft(people["anna"]).json()["warnings"] == []   # nothing fired: no warning
    clock("2026-11-07T00:01:00+00:00")
    r = _soft(people["anna"], text_sha256=_sha("второе"))
    assert r.status_code == 201, r.text
    assert _codes(r)[-1] == "OVERRIDE_REASON_MISSING"
    assert "OVERRIDE_REASON_MISSING" not in r.json()["overridden_rules"]
    assert r.json()["override_reason"] is None
    assert pg.value("select count(*) from crm_contact_permits") == "2"


def test_override_reason_without_override_stays_400_for_strict(people: dict[str, str],
                                                               pg: PgCluster,
                                                               clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], override_reason=REASON)
    assert r.status_code == 400 and "override_reason" in r.text
    r = _soft(people["anna"], override_reason="x" * 601)
    assert r.status_code == 400 and "override_reason" in r.text
    assert pg.value("select count(*) from crm_contact_permits") == "0"


# ── parts ≤ 3 (soft only) ───────────────────────────────────────────────────

# The strict answer to parts: 3, byte for byte.
STRICT_PARTS_3 = {"error": {"code": "VALIDATION_ERROR", "message": "Invalid request payload",
                            "details": [{"type": "less_than_equal", "loc": ["body", "parts"]}]}}


# The same answer when another field is invalid too.
STRICT_PARTS_3_BAD_SHA = {"error": {
    "code": "VALIDATION_ERROR", "message": "Invalid request payload",
    "details": [{"type": "string_pattern_mismatch", "loc": ["body", "text_sha256"]},
                {"type": "less_than_equal", "loc": ["body", "parts"]}]}}
STRICT_PATCH_3_BAD_ID = {"error": {
    "code": "VALIDATION_ERROR", "message": "Invalid request payload",
    "details": [{"type": "too_long", "loc": ["body", "msg_ids"]}]}}


def test_parts_3_soft_accepted_4_refused_strict_unchanged(people: dict[str, str],
                                                          pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _soft(people["anna"], parts=3)
    assert r.status_code == 201 and r.json()["parts"] == 3, r.text
    r = _soft(people["anna"], parts=4)
    assert r.status_code == 400 and "parts" in r.text
    strict = _reserve(people["anna"], parts=3)
    assert strict.status_code == 400
    assert strict.json() == STRICT_PARTS_3, strict.text
    # Media stays a 2-part declaration only.
    r = _soft(people["anna"], parts=3,
              media=[{"part": 2, "kind": "voice", "duration_s": 5}])
    assert r.status_code == 400 and "media" in r.text
    assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_sql_refuses_parts_3_for_an_agent_key(people: dict[str, str], pg: PgCluster) -> None:
    """Defense in depth: mode soft from a key the registry knows as an agent's is
    strict – parts 3 is a bad argument there."""
    pg.sql("set session_replication_role = replica; insert into crm_agents (name, owner) "
           "values ('robot', 'o') on conflict do nothing; "
           "set session_replication_role = origin;")
    req = json.dumps({"channel": "founder_dm", "purpose": "reply", "text_sha256": _sha("a"),
                      "parts": 3, "mode": "soft"})
    out = pg.sql(f"select crm_reserve_contact('{people['anna']}', '{req}', '{{}}', "
                 "'{\"key_name\": \"robot\"}')", check=False)
    assert out.returncode != 0 and "bad arguments" in out.stderr


def test_sql_mode_soft_of_an_agent_key_is_strict(people: dict[str, str], pg: PgCluster) -> None:
    pg.sql("set session_replication_role = replica; insert into crm_agents (name, owner) "
           "values ('robot', 'o') on conflict do nothing; "
           "set session_replication_role = origin;")
    facts = json.dumps({"tg_last_inbound_at": "2026-11-06T10:05:00+00:00", "tg_owes": True,
                        "coverage": "known", "status": "open"})
    for n, key in enumerate(("robot", "robot", "human")):
        req = json.dumps({"channel": "founder_dm", "purpose": "reply",
                          "text_sha256": _sha(f"m{n}"), "mode": "soft"})
        ctx = json.dumps({"actor": key, "actor_kind": "agent", "key_name": key,
                          "now": f"2026-11-07T00:0{n}:00+00:00"})
        out = json.loads(pg.value(f"select crm_reserve_contact('{people['anna']}', "
                                  f"'{req}', '{facts}', '{ctx}')"))
        if n == 0:
            assert out["body"]["policy"]["mode"] == "strict", out
        elif n == 1:
            assert out.get("error") == "TOO_SOON", out
        else:
            assert out["body"]["policy"]["mode"] == "soft", out
            assert "TOO_SOON" in out["body"]["overridden_rules"], out


def _three_parts(at1: str, at2: str, at3: str, third: str = "И третье") -> list[dict[str, Any]]:
    return [{"chat_tg_id": fx.TG_ANNA, "msg_id": 20 + i, "author": "founder", "text": t,
             "sent_at": a}
            for i, (t, a) in enumerate((("Первое", at1), ("Второе", at2), (third, at3)))]


def test_parts_3_reconciliation_claims_three_text_parts(people: dict[str, str], pg: PgCluster,
                                                        clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _soft(people["anna"], parts=3, text_sha256=crm_contacts.text_sha256("Первое"))
    assert r.status_code == 201, r.text
    _archive(pg, *_three_parts("2026-11-07T00:00:10+00:00", "2026-11-07T00:00:40+00:00",
                               "2026-11-07T00:01:30+00:00"))
    row = _permit_row(pg, r.json()["permit_id"])
    assert row["state"] == "confirmed" and row["msg_ids"] == [20, 21, 22], row
    assert _unlogged(pg) == []


@pytest.mark.parametrize(("at3", "third"), [
    ("2026-11-07T00:02:30+00:00", "И третье"),            # past 2 minutes of part 1
    ("2026-11-07T00:01:30+00:00", "[голосовое 0:12]"),    # not plain text
])
def test_parts_3_third_part_only_text_within_two_minutes(people: dict[str, str], pg: PgCluster,
                                                         clock: Any, at3: str,
                                                         third: str) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _soft(people["anna"], parts=3, text_sha256=crm_contacts.text_sha256("Первое"))
    assert r.status_code == 201, r.text
    _archive(pg, *_three_parts("2026-11-07T00:00:10+00:00", "2026-11-07T00:00:40+00:00",
                               at3, third))
    row = _permit_row(pg, r.json()["permit_id"])
    assert row["msg_ids"] == [20, 21], row
    assert _unlogged(pg) == [22]


def test_parts_3_patch_with_three_ids(people: dict[str, str], pg: PgCluster,
                                      clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _soft(people["anna"], parts=3)
    out = _patch(r.json()["contact_event_id"], key=_OWNER, state="sent",
                 chat_tg_id=fx.TG_ANNA, msg_ids=[30, 31, 32])
    assert out.status_code == 200 and out.json()["msg_ids"] == [30, 31, 32], out.text


def test_strict_patch_with_three_ids_is_todays_400(people: dict[str, str], pg: PgCluster,
                                                  clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], parts=2)
    out = _patch(r.json()["contact_event_id"], state="sent", chat_tg_id=fx.TG_ANNA,
                 msg_ids=[30, 31, 32])
    assert out.status_code == 400 and out.json() == {"error": {
        "code": "VALIDATION_ERROR", "message": "Invalid request payload",
        "details": [{"type": "too_long", "loc": ["body", "msg_ids"]}]}}, out.text


def test_parts_3_patch_refuses_an_archived_voice_as_part_3(people: dict[str, str],
                                                           pg: PgCluster,
                                                           clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _soft(people["anna"], parts=3, text_sha256=crm_contacts.text_sha256("Первое"))
    for item in _three_parts("2026-11-07T00:00:10+00:00", "2026-11-07T00:00:40+00:00",
                             "2026-11-07T00:01:30+00:00", "[голосовое 0:12]"):
        _dm(pg, item["chat_tg_id"], item["msg_id"], item["author"], item["text"],
            item["sent_at"])
    out = _patch(r.json()["contact_event_id"], key=_OWNER, state="sent",
                 chat_tg_id=fx.TG_ANNA, msg_ids=[20, 21, 22])
    assert out.status_code == 422 and out.json()["error"]["details"]["reason"] == \
        "part3_not_text", out.text


def test_soft_override_counts_in_the_key_ceiling(people: dict[str, str], pg: PgCluster,
                                                 clock: Any) -> None:
    """(the part with a replacement): the ceiling counts every soft
    follow-up or override permit, and an override request is refused past it."""
    _anna_answered(pg)
    clock("2026-11-07T11:00:00+00:00")
    pg.sql("update crm_policy set soft_key_persons_per_day = 1")
    r = _soft(people["anna"], override=True, override_reason=REASON)
    assert r.status_code == 201 and r.json()["rule"] == "override", r.text
    kira = _kira(pg)
    r = _soft(kira, purpose="followup", override_reason=REASON)
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    assert r.json()["error"]["details"]["scope"] == "key_ceiling"
    r = _soft(kira, override=True, override_reason=REASON)
    assert r.status_code == 429 and _code(r) == "DAILY_CAP", r.text
    assert pg.value("select count(*) from crm_contact_permits "
                    f"where person_id = '{kira}'") == "0"
    # Anna is already among the key's persons: never stopped by the ceiling.
    r = _soft(people["anna"], override=True, override_reason=REASON,
              text_sha256=_sha("ещё раз"))
    assert r.status_code == 201, r.text


def test_soft_duplicate_text_of_an_unfinished_permit_is_refused(people: dict[str, str],
                                                                pg: PgCluster,
                                                                clock: Any) -> None:
    """the same text again while the first permit is unfinished (or
    minutes old) is a double send – refused in soft mode; an older finished one
    stays a warning. Strict keeps today's warning (test_contacts)."""
    clock("2026-11-07T00:00:00+00:00")
    first = _soft(people["anna"], text_sha256=_sha("ссылка"))
    assert first.status_code == 201, first.text
    clock("2026-11-07T00:01:00+00:00")
    for extra in ({}, {"override": True}):
        r = _soft(people["anna"], text_sha256=_sha("ссылка"), override_reason=REASON, **extra)
        assert r.status_code == 409 and _code(r) == "DUPLICATE_TEXT", (extra, r.text)
        assert r.json()["error"]["details"]["contact_event_id"] == \
            first.json()["contact_event_id"]
    assert pg.value("select count(*) from crm_contact_permits") == "1"
    assert _patch(first.json()["contact_event_id"], key=_OWNER,
                  state="sent").status_code == 200
    clock("2026-11-07T00:05:00+00:00")   # finished, but minutes old
    r = _soft(people["anna"], text_sha256=_sha("ссылка"), override_reason=REASON)
    assert r.status_code == 409 and _code(r) == "DUPLICATE_TEXT", r.text
    clock("2026-11-07T02:00:00+00:00")
    r = _soft(people["anna"], text_sha256=_sha("ссылка"), override_reason=REASON)
    assert r.status_code == 201 and "DUPLICATE_TEXT" in _codes(r), r.text


# ── a confirmed 3-part turn is ONE turn ──────────────────────────

@pytest.mark.parametrize("parts", [2, 3])
def test_strict_followup_after_a_confirmed_multi_part_founder_turn(
        people: dict[str, str], pg: PgCluster, clock: Any, monkeypatch: pytest.MonkeyPatch,
        parts: int) -> None:
    """A soft reply of 2 or 3 parts, all archived and confirmed: one turn. 25.5 h
    later the strict agent's one follow-up is 201 either way, and /debts lists
    the person as followup_due with one turn since her message."""
    clock("2026-11-07T08:00:00+00:00")
    r = _soft(people["anna"], parts=parts, text_sha256=crm_contacts.text_sha256("Первое"))
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    _archive(pg, *_three_parts("2026-11-07T08:00:10+00:00", "2026-11-07T08:00:40+00:00",
                               "2026-11-07T08:01:00+00:00")[:parts])
    row = _permit_row(pg, r.json()["permit_id"])
    assert row["state"] == "confirmed" and row["msg_ids"] == [20, 21, 22][:parts], row
    item, _ = _anna_debt(monkeypatch, people["anna"], "2026-11-08T09:30:00+00:00")
    assert item is not None and item["turns_since_inbound"] == 1, item
    clock("2026-11-08T09:30:00+00:00")
    out = _reserve(people["anna"], purpose="followup")
    assert out.status_code == 201 and out.json()["rule"] == "followup", out.text
    assert out.json()["policy"]["turns_since_inbound"] == 1


def test_parts_3_claimed_part_3_is_rejudged_when_archived(
        people: dict[str, str], pg: PgCluster, clock: Any,
        monkeypatch: pytest.MonkeyPatch) -> None:
    """PATCH claims three ids before the archive has them; the archived
    part 3 turns out a voice note → taken off the permit, an unlogged outbound.
    the confirmed permit now claims 2 messages, so its turn holds 2 –
    the dropped voice is a second turn of ours: /debts lists no
    follow-up due and the strict agent's follow-up next day is FOLLOWUP_LIMIT."""
    clock("2026-11-07T08:00:00+00:00")
    r = _soft(people["anna"], parts=3, text_sha256=crm_contacts.text_sha256("Первое"))
    out = _patch(r.json()["contact_event_id"], key=_OWNER, state="sent",
                 chat_tg_id=fx.TG_ANNA, msg_ids=[20, 21, 22])
    assert out.status_code == 200, out.text
    _archive(pg, *_three_parts("2026-11-07T08:00:10+00:00", "2026-11-07T08:00:40+00:00",
                               "2026-11-07T08:01:30+00:00", "[голосовое 0:12]"))
    row = _permit_row(pg, r.json()["permit_id"])
    assert row["msg_ids"] == [20, 21] and row["state"] == "confirmed", row
    assert _unlogged(pg) == [22]
    # The card / /debts (Python mirror) and the guard (SQL) agree: two turns.
    item, _ = _anna_debt(monkeypatch, people["anna"], "2026-11-08T09:30:00+00:00")
    assert item is None, item
    clock("2026-11-08T09:30:00+00:00")
    out = _reserve(people["anna"], purpose="followup")
    assert out.status_code == 409 and _code(out) == "FOLLOWUP_LIMIT", out.text
    assert out.json()["error"]["details"]["turns_since_inbound"] == 2, out.text


# ── strict validation answers are unchanged, byte for byte ─────

def test_strict_validation_of_parts_3_with_another_error_is_the_base_answer(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    r = _reserve(people["anna"], parts=3, text_sha256="nothex")
    assert r.status_code == 400 and r.json() == STRICT_PARTS_3_BAD_SHA, r.text
    pr = _reserve(people["anna"], parts=2)
    out = _patch(pr.json()["contact_event_id"], state="sent", chat_tg_id=fx.TG_ANNA,
                 msg_ids=[0, 31, 32])
    assert out.status_code == 400 and out.json() == STRICT_PATCH_3_BAD_ID, out.text


def test_model_documents_the_answer_shapes_and_an_action_per_code(people: dict[str, str]
                                                                  ) -> None:
    """(docs only): the self-description names the three 201 shapes and
    what the operator does on each soft code; strict answers are unchanged."""
    from tests.test_contacts import client
    modes = client.get(f"{_BASE}/model", headers=_h(idem=None)).json()["contact"]["modes"]
    assert set(modes["answer_shapes"]) == {"soft", "strict", "client_care"}
    assert set(modes["actions"]) >= {
        "CONTACT_BLOCKED", "NEVER_WROTE", "PERSON_CLOSED", "PERSON_BOUGHT_NO_OUTREACH",
        "STALE_VIEW", "INBOUND_NOT_NEW", "INBOUND_UNKNOWN", "DUPLICATE_TEXT", "DAILY_CAP",
        "TOO_SOON", "FOLLOWUP_LIMIT", "OUTSIDE_WINDOW", "PERSON_POSTPONED",
        "OVERRIDE_REASON_MISSING"}


# ── races, replay ────────────────────────────────────────────────────────────

def _parallel(pid: str, keys: list[str]) -> list[Any]:
    results: list[Any] = [None] * len(keys)
    gate = threading.Barrier(len(keys))

    def call(i: int, key: str) -> None:
        own = TestClient(app, raise_server_exceptions=False)
        gate.wait()
        results[i] = own.post(f"{_BASE}/persons/{pid}/contact-events",
                              json={"channel": "founder_dm", "purpose": "reply",
                                    "text_sha256": _sha(f"par-{i}"),
                                    "override_reason": REASON} if key == _OWNER else
                              {"channel": "founder_dm", "purpose": "reply",
                               "text_sha256": _sha(f"par-{i}")},
                              headers=_h(key))

    threads = [threading.Thread(target=call, args=(i, k)) for i, k in enumerate(keys)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_parallel_soft_reservations_serialise(people: dict[str, str], pg: PgCluster,
                                              clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    out = _parallel(people["anna"], [_OWNER, _OWNER])
    assert [r.status_code for r in out] == [201, 201], [r.text for r in out]
    rules = sorted(len(r.json()["overridden_rules"]) for r in out)
    # Exactly one saw the other's permit (serialised under the person lock).
    assert rules[0] == 0 and rules[1] > 0
    assert pg.value("select count(*) from crm_contact_permits") == "2"


def test_parallel_soft_and_strict(people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    soft, strict = _parallel(people["anna"], [_OWNER, "crmkey_test_alpha_secret"])
    assert soft.status_code == 201, soft.text
    if strict.status_code == 201:      # strict went first: soft saw it
        assert "TOO_SOON" in soft.json()["overridden_rules"]
        assert pg.value("select count(*) from crm_contact_permits") == "2"
    else:                              # soft went first: strict refused as today
        assert strict.status_code == 409 and _code(strict) == "TOO_SOON", strict.text
        assert soft.json()["overridden_rules"] == []
        assert pg.value("select count(*) from crm_contact_permits") == "1"


def test_soft_replay_answers_the_stored_201(people: dict[str, str], pg: PgCluster,
                                            clock: Any) -> None:
    clock("2026-11-07T00:00:00+00:00")
    _soft(people["anna"])
    clock("2026-11-07T00:01:00+00:00")
    idem = "a3c1f6e0-0000-4000-8000-000000000896"
    first = _soft(people["anna"], idem=idem, text_sha256=_sha("b"), override_reason=REASON)
    assert first.status_code == 201 and "TOO_SOON" in _codes(first), first.text
    clock("2026-11-09T11:00:00+00:00")
    again = _soft(people["anna"], idem=idem, text_sha256=_sha("b"), override_reason=REASON)
    assert again.status_code == 201 and again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert pg.value("select count(*) from crm_contact_permits") == "2"


# ── the migration ────────────────────────────────────────────────────────────

def _function(path: Any, name: str) -> str:
    match = re.search(rf"create or replace function public\.{name}\(.*?\n\$\$;",
                      path.read_text(), re.S)
    assert match, f"{name} missing in {path.name}"
    return match[0]


def _check_def(pg: PgCluster, name: str) -> str:
    return pg.value("select pg_get_constraintdef(oid) from pg_constraint "
                    f"where conname = 'crm_contact_permits_{name}_check'")


