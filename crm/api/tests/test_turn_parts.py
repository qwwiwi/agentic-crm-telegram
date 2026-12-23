"""A two-part turn (a text and a voice note as part 2) under one ``reply`` permit with
``parts: 2``: what PATCH and the DM archive accept as the second part. Permits here
declare no ``media``; the declared-media turn is test_turn_media.
"""

from __future__ import annotations

from typing import Any

import pytest

from app import crm_contacts
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster
from tests.test_contacts import (  # noqa: F401 – fixtures used by name
    _code, _dm_batch, _env, _patch, _q, _reserve, clock, people,
)

TEXT = "Ответ на ваш вопрос, подробнее голосом ниже"
TEXT_SHA = crm_contacts.text_sha256(TEXT)
VOICE = "[голосовое 0:41]"
VOICE_TRANSCRIBED = "[голосовое 0:41] Расшифровка: подробности голосом"
MSG_TEXT, MSG_VOICE = 10, 11
AT_RESERVE = "2026-11-07T00:00:00+00:00"
AT_TEXT = "2026-11-07T00:00:20+00:00"
AT_VOICE = "2026-11-07T00:00:50+00:00"
AT_VOICE_LATE = "2026-11-07T00:04:00+00:00"
# The next day, 14:00 MSK: > 24 h after the turn, inside the initiative window.
AT_NEXT_DAY = "2026-11-08T11:00:00+00:00"
# The same day, 14:00 MSK: inside the window, < 24 h after the turn.
AT_SAME_DAY = "2026-11-07T11:00:00+00:00"


def _reserve_turn(pid: str, parts: int = 2) -> int:
    r = _reserve(pid, text_sha256=TEXT_SHA, parts=parts)
    assert r.status_code == 201 and r.json()["rule"] == "reply", r.text
    return int(r.json()["contact_event_id"])


def _text_item(at: str = AT_TEXT) -> dict[str, Any]:
    return {"chat_tg_id": fx.TG_ANNA, "msg_id": MSG_TEXT, "author": "founder",
            "text": TEXT, "sent_at": at}


def _voice_item(at: str = AT_VOICE, text: str = VOICE) -> dict[str, Any]:
    return {"chat_tg_id": fx.TG_ANNA, "msg_id": MSG_VOICE, "author": "founder",
            "text": text, "media_kind": "media", "sent_at": at}


def _archive(pg: PgCluster, *items: dict[str, Any]) -> None:
    """The watcher's batch + the dialog stamps it writes (our last message)."""
    _dm_batch(list(items))
    last = max(i["sent_at"] for i in items)
    pg.sql(f"update crm_applications set last_founder_msg_at = greatest("
           f"last_founder_msg_at, '{last}'), last_sender = 'founder' where id = '{fx.APP_ANNA}'")


def _permit(pg: PgCluster) -> dict[str, Any]:
    rows = _q(pg, "select json_agg(row_to_json(p) order by id) from crm_contact_permits p")
    assert isinstance(rows, list) and len(rows) == 1, rows
    return rows[0]


def _unlogged(pg: PgCluster) -> list[int]:
    out = _q(pg, "select coalesce(json_agg(msg_id order by msg_id), '[]') "
                 "from crm_unlogged where resolved_at is null")
    return out if isinstance(out, list) else []


def _kinds(pg: PgCluster, pid: str) -> list[str]:
    out = _q(pg, "select coalesce(json_agg(kind order by id), '[]') from crm_events "
                 f"where person_id = '{pid}' "
                 "and (kind like 'contact_%' or kind = 'unlogged_outbound')")
    return out if isinstance(out, list) else []


# ── reserve ──────────────────────────────────────────────────────────────────

def test_reserve_parts2_reply_accepts_declared_media(people: dict[str, str],
                                                    pg: PgCluster, clock: Any) -> None:
    """``parts: 2`` + ``reply`` is one permit; ``media`` declared at
    reserve is accepted and echoed (before C2: 400 extra_forbidden); without
    ``media`` the body has no such key, as before."""
    clock(AT_RESERVE)
    media = [{"part": 2, "kind": "voice", "duration_s": 41, "asset_sha256": "a" * 64}]
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, parts=2, media=media)
    assert r.status_code == 201, r.text
    assert (r.json()["media"], r.json()["parts_claimed"]) == (media, 0)
    pg.sql("truncate crm_contact_permits cascade")
    r = _reserve(people["anna"], text_sha256=TEXT_SHA, parts=2)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["rule"], body["purpose"], body["parts"]) == ("reply", "reply", 2)
    assert "media" not in body and "parts_claimed" not in body


def test_second_reply_permit_for_the_voice_after_the_text_is_refused(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Two permits for one turn (text, then a separate one for the voice) do not
    work: once the text is ours, «reply» has nothing left to answer and the
    second permit is judged as an initiative – TOO_SOON from the text."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"], parts=1)
    _archive(pg, _text_item())
    assert _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA,
                  msg_ids=[MSG_TEXT]).status_code == 200
    clock(AT_TEXT.replace(":20+", ":30+"))
    r = _reserve(people["anna"], text_sha256=crm_contacts.text_sha256(VOICE))
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    assert r.json()["error"]["details"]["last_outbound_at"].startswith("2026-11-07T00:00:20")


# ── PATCH (finish) ───────────────────────────────────────────────────────────

def test_patch_text_and_voice_ids_before_archive_then_archive_confirms(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """PATCH with [text, voice] before the archive: sent; the archive confirms by
    the claimed ids, no debt."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"])
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200 and r.json()["changed"] is True, r.text
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("sent", [MSG_TEXT, MSG_VOICE])
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []


@pytest.mark.parametrize("voice_text", [VOICE, VOICE_TRANSCRIBED])
def test_voice_archived_before_patch_is_claimed_as_part_two(
        people: dict[str, str], pg: PgCluster, clock: Any, voice_text: str) -> None:
    """The archiver is faster than the PATCH: the text confirms by hash, the
    voice within 2 minutes becomes part 2 – no debt, with or without the
    transcript; the PATCH afterwards (two ids or one) changes nothing."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"])
    _archive(pg, _text_item(), _voice_item(text=voice_text))
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []
    for ids in ([MSG_TEXT, MSG_VOICE], [MSG_TEXT]):
        r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=ids)
        assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert _permit(pg)["msg_ids"] == [MSG_TEXT, MSG_VOICE]


def test_voice_in_a_later_archive_batch_within_two_minutes_is_claimed(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    _archive(pg, _text_item())
    assert _permit(pg)["msg_ids"] == [MSG_TEXT]
    _archive(pg, _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []


def test_patch_one_id_of_two_then_archive_claims_the_voice(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """PATCH sent with only the text id (the voice ack was lost / voice never
    reported): the archive adds the voice as part 2."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"])
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT])
    assert r.status_code == 200 and r.json()["changed"] is True, r.text
    # Without media the answer stays today's (no parts_claimed); a permit with
    # declared media reports it (test_turn_media).
    assert "parts_claimed" not in r.json()
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []


def test_patch_never_comes_archive_confirms_text_and_voice(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """No PATCH at all (the agent died after both sends): the text confirms by
    hash, the voice is part 2, the reservation is not expired-and-counted."""
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    clock("2026-11-07T00:30:00+00:00")  # past the reservation's expiry
    _archive(pg, _text_item(), _voice_item())
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT, MSG_VOICE])
    assert _unlogged(pg) == []
    assert _kinds(pg, people["anna"]).count("contact_confirmed") == 1


def test_voice_transcript_resent_later_changes_nothing(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The watcher re-sends the voice with its transcript: the archive row is
    immutable, the claimed id stays claimed, no new event or debt."""
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    _archive(pg, _text_item(), _voice_item())
    before = _kinds(pg, people["anna"])
    _archive(pg, _voice_item(text=VOICE_TRANSCRIBED))
    assert _kinds(pg, people["anna"]) == before
    assert _permit(pg)["msg_ids"] == [MSG_TEXT, MSG_VOICE]
    assert _unlogged(pg) == []
    assert pg.value(f"select text from crm_dm_messages where chat_tg_id = {fx.TG_ANNA} "
                    f"and msg_id = {MSG_VOICE}") == VOICE


def test_any_founder_message_within_two_minutes_is_claimed_as_part_two(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """The part-2 claim is not voice-specific: a plain text the owner typed by
    hand 30 s after the agent's text is swallowed into the permit."""
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    hand = {"chat_tg_id": fx.TG_ANNA, "msg_id": MSG_VOICE, "author": "founder",
            "text": "Ок, жду ответа", "sent_at": AT_VOICE}
    _archive(pg, _text_item(), hand)
    p = _permit(pg)
    # Kept for a permit WITHOUT media ; with declared media
    # only the voice is part 2 (test_turn_media).
    assert p["msg_ids"] == [MSG_TEXT, MSG_VOICE]
    assert _unlogged(pg) == []


# ── late voice and the 1-part permit of today's agent ────────────────────────

def test_late_voice_after_two_minutes_is_unlogged_and_burns_the_followup(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """A voice 3 min 40 s after the text is a turn of its own: an
    unlogged_outbound debt, and it uses the person's single follow-up. Kept by
    design: the agent sends the voice within 100 s or not at all."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"])
    _archive(pg, _text_item(), _voice_item(at=AT_VOICE_LATE))
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT])
    assert _unlogged(pg) == [MSG_VOICE]
    # A PATCH with both ids does not take the debt back: the permit is closed.
    r = _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA, msg_ids=[MSG_TEXT, MSG_VOICE])
    assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert _unlogged(pg) == [MSG_VOICE]
    clock(AT_NEXT_DAY)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "FOLLOWUP_LIMIT", r.text
    assert r.json()["error"]["details"]["turns_since_inbound"] == 2


@pytest.mark.parametrize("voice_text", [VOICE, VOICE_TRANSCRIBED])
def test_one_part_permit_with_voice_is_unlogged_but_one_turn(
        people: dict[str, str], pg: PgCluster, clock: Any, voice_text: str) -> None:
    """An agent that reserves ``parts: 1``: a PATCH naming the voice too is
    refused while the permit is open, a voice 30 s after its text is an
    unlogged_outbound debt (the 1-part permit cannot claim it), yet the archive
    counts the two as one turn. Once the permit is confirmed, the same PATCH is
    a silent 200 ``changed: false`` (the closed-state answer comes before the
    ids are checked) and the debt stays."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"], parts=1)
    both = {"state": "sent", "chat_tg_id": fx.TG_ANNA, "msg_ids": [MSG_TEXT, MSG_VOICE]}
    r = _patch(eid, **both)
    assert r.status_code == 422 and _code(r) == "VALIDATION_ERROR", r.text
    _archive(pg, _text_item(), _voice_item(text=voice_text))
    p = _permit(pg)
    assert (p["state"], p["msg_ids"]) == ("confirmed", [MSG_TEXT])
    assert _unlogged(pg) == [MSG_VOICE]
    r = _patch(eid, **both)
    assert r.status_code == 200 and r.json()["changed"] is False, r.text
    assert _unlogged(pg) == [MSG_VOICE]
    clock(AT_NEXT_DAY)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text


# ── turn counting: FOLLOWUP_LIMIT / TOO_SOON ─────────────────────────────────

def test_text_and_voice_within_two_minutes_is_one_turn(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Archived text + voice 30 s apart (a confirmed 2-part permit): one turn –
    the follow-up stays available the next day."""
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    _archive(pg, _text_item(), _voice_item())
    clock(AT_NEXT_DAY)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text
    assert r.json()["policy"]["turns_since_inbound"] == 1


def test_too_soon_reports_the_voice_as_last_outbound(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """Within the 24 h: TOO_SOON; ``last_outbound_at`` is part 2 (the voice):
    every message of the turn moves the last outbound. The 24 h then run from
    the voice – 30 s later than from the text, invisible here because the next
    window opens at 10:00 MSK anyway."""
    clock(AT_RESERVE)
    _reserve_turn(people["anna"])
    _archive(pg, _text_item(), _voice_item())
    clock(AT_SAME_DAY)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 409 and _code(r) == "TOO_SOON", r.text
    details = r.json()["error"]["details"]
    assert details["last_outbound_at"].startswith("2026-11-07T00:00:50"), details
    # 24 h after the text falls at night: the next window opens at 10:00 MSK.
    assert details["next_allowed_at"].startswith("2026-11-08T07:00:00"), details


def test_sent_permit_with_two_ids_before_archive_is_one_turn(
        people: dict[str, str], pg: PgCluster, clock: Any) -> None:
    """PATCH [text, voice], the archive not there yet: the permit alone is the
    turn (at the reservation time) – the follow-up is still available."""
    clock(AT_RESERVE)
    eid = _reserve_turn(people["anna"])
    assert _patch(eid, state="sent", chat_tg_id=fx.TG_ANNA,
                  msg_ids=[MSG_TEXT, MSG_VOICE]).status_code == 200
    clock(AT_NEXT_DAY)
    r = _reserve(people["anna"], purpose="followup")
    assert r.status_code == 201 and r.json()["rule"] == "followup", r.text
    assert r.json()["policy"]["turns_since_inbound"] == 1
