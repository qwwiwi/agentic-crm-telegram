"""F4 bound_verdict: an «ок» never hides another chat's question of the same second."""

from datetime import datetime, timezone

from app import crm_api

T = "2026-11-08T00:00:00+00:00"
AT = datetime(2026, 11, 8, tzinfo=timezone.utc)


def _m(chat: int, msg_id: int) -> dict:
    return {"chat_tg_id": chat, "msg_id": msg_id, "sent_at": T, "author": "lead"}


def test_ack_in_one_chat_never_hides_a_question_in_another_chat_same_second() -> None:
    app = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_msg_id": 102}
    tail = [_m(1, 102), _m(1, 101), _m(2, 5)]
    assert crm_api.bound_verdict([app], AT, tail) is None


def test_ack_alone_in_its_second_still_binds() -> None:
    app = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_msg_id": 102}
    assert crm_api.bound_verdict([app], AT, [_m(1, 102)]) is False


# ── The same-second read is capped at _SAME_SECOND ──

OLDER = "2026-11-07T23:59:59+00:00"


def test_a_full_same_second_tail_is_unknown_not_an_ack() -> None:
    """20 messages of chat 1 in the latest second fill the read; chat 2's
    question of that second is the 21st and never read – the second is not
    proven complete, so the «ок» bound to chat 1's newest is no verdict."""
    cap = crm_api._SAME_SECOND
    app = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_msg_id": 100 + cap}
    full = [_m(1, 100 + cap - i) for i in range(cap)] + [_m(2, 5)]
    assert crm_api.bound_verdict([app], AT, full) is None
    assert crm_api.bound_verdict([app], AT, full[:cap]) is None
    # By time the same: a full tail of that second is never «exactly one».
    by_time = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_at": T}
    assert crm_api.bound_verdict([by_time], AT, full[:cap]) is None


def test_a_full_tail_reaching_an_older_second_still_binds() -> None:
    """The read reached an older second: the latest one is complete – the
    «ок» of the only chat in it still binds (no over-correction)."""
    cap = crm_api._SAME_SECOND
    app = {"tg_id": 1, "ai_needs_reply": False, "ai_needs_reply_inbound_msg_id": 100 + cap}
    tail = [_m(1, 100 + cap - i) for i in range(cap - 1)]
    tail.append({"chat_tg_id": 2, "msg_id": 5, "sent_at": OLDER, "author": "lead"})
    assert len(tail) == cap
    assert crm_api.bound_verdict([app], AT, tail) is False
