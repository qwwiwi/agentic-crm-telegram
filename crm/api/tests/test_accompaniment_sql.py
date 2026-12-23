"""The accompaniment chat of a person in SQL: owner / member, relink, unlink, replay,
merged people, two owners racing for one chat. Chat ids and titles are synthetic.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
import uuid
from typing import Any

import pytest

from tests import crm_fixtures as fx
from tests.pgrest_harness import PG_BIN, PgCluster

C1, C2, C3 = -1009000000001, -1009000000002, -1009000000003
TITLE = "Сопровождение тест-1"
NEW_KINDS = ("accompaniment_chat_set", "accompaniment_chat_removed")
KINDS_0131 = ("status_changed", "note_added", "tag_added", "tag_removed",
              "next_action_set", "next_action_done", "promise_added", "promise_resolved",
              "contact_reserved", "contact_sent", "contact_failed", "contact_confirmed",
              "contact_inbound", "temperature_set", "backfilled", "primary_contact_set",
              "unlogged_outbound", "evidence_mismatch", "payment_link_issued",
              "payment_received", "payment_adjusted", "promise_moved")
FUNCS = ("crm_set_accompaniment_chat(uuid, jsonb, jsonb)",
         "crm_accompaniment_of(jsonb)",
         "crm_accompaniment_by_chat(bigint)")


def _q(obj: Any) -> str:
    return "'" + json.dumps(obj, ensure_ascii=False).replace("'", "''") + "'::jsonb"


def _ctx(req: dict[str, Any], key: str | None, version: int | None) -> dict[str, Any]:
    ctx: dict[str, Any] = {"actor": "seller-key", "actor_kind": "agent", "key_name": "seller-key",
                           "idem_key": key if key is not None else str(uuid.uuid4()),
                           "body_sha256": hashlib.sha256(
                               json.dumps(req, sort_keys=True).encode()).hexdigest(),
                           "route": "/crm/v1/persons/{person_id}/accompaniment-chat",
                           "founder_tg": fx.FOUNDER}
    if version is not None:
        ctx["expected_version"] = version
    return ctx


def _req(chat: int | None, role: str | None, title: str | None) -> dict[str, Any]:
    req: dict[str, Any] = {"chat_id": chat}
    if role is not None:
        req["role"] = role
    if title is not None:
        req["title"] = title
    return req


def _set_sql(person: str, chat: int | None, role: str | None = None, *,
             title: str | None = None, key: str | None = None,
             version: int | None = None) -> str:
    req = _req(chat, role, title)
    return (f"select crm_set_accompaniment_chat('{person}', {_q(req)}, "
            f"{_q(_ctx(req, key, version))})::text")


def _set(pg: PgCluster, person: str, chat: int | None, role: str | None = None,
         **kw: Any) -> dict[str, Any]:
    return json.loads(pg.value(_set_sql(person, chat, role, **kw)))


def _err(pg: PgCluster, statement: str) -> str:
    """Runs a statement that must fail; returns stderr with the SQLSTATE in it."""
    out = pg.run("psql", "-h", pg.socket_dir, "-U", "postgres", "-d", pg.db,
                 "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-At", "-c", statement,
                 check=False)
    assert out.returncode != 0, out.stdout
    return out.stderr


def _of(pg: PgCluster, people: list[str]) -> dict[str, Any]:
    return json.loads(pg.value(f"select crm_accompaniment_of({_q(people)})::text"))


def _by_chat(pg: PgCluster, chat: int) -> Any:
    out = pg.value(f"select crm_accompaniment_by_chat({chat})::text")
    return json.loads(out) if out else None


def _version(pg: PgCluster, person: str) -> int:
    return int(pg.value(f"select coalesce((crm_current('{person}')).version, 0)"))


def _rows(pg: PgCluster) -> list[dict[str, Any]]:
    out = pg.value("select coalesce(jsonb_agg(to_jsonb(c) order by c.id), '[]')::text "
                   "from crm_accompaniment_chats c")
    return list(json.loads(out))


def _events(pg: PgCluster) -> list[dict[str, Any]]:
    out = pg.value("select coalesce(jsonb_agg(jsonb_build_object('person_id', person_id, "
                   "'kind', kind, 'payload', payload) order by id), '[]')::text "
                   "from crm_events where kind like 'accompaniment%'")
    return list(json.loads(out))


def _merge(pg: PgCluster, winner: str, loser: str) -> None:
    out = json.loads(pg.value(f"select crm_person_merge('{winner}', '{loser}', 'test', "
                              "'same person')::text"))
    assert pg.value(f"select crm_person_root('{loser}')") == winner, out


@pytest.fixture
def ids(pg: PgCluster) -> dict[str, str]:
    return fx.seed(pg)


# ── one owner per chat ────────────────────────────────────────────────────

def test_second_owner_of_a_chat_is_refused(pg: PgCluster, ids: dict[str, str]) -> None:
    first = _set(pg, ids["anna"], C1, "owner")
    assert first["http"] == 200 and first["body"]["changed"] is True, first
    second = _set(pg, ids["boris"], C1, "owner")
    assert second["http"] == 409 and second["error"] == "ACCOMPANIMENT_CHAT_HAS_OWNER", second
    assert second["details"]["owner_person_id"] == ids["anna"]
    # Refused before the first write: no row, no event, no bump for the second one.
    assert [r["person_id"] for r in _rows(pg)] == [ids["anna"]]
    assert [e["person_id"] for e in _events(pg)] == [ids["anna"]]
    assert _version(pg, ids["boris"]) == 0
    # Decided before any write: the refusal consumed no link id (an attempted
    # insert caught by the index would have).
    nxt = _set(pg, ids["gleb"], C2, "owner")
    assert nxt["http"] == 200, nxt
    link_ids = [r["id"] for r in _rows(pg)]
    assert link_ids[1] == link_ids[0] + 1, link_ids
    # The index is the last line of defence: a direct second insert violates it.
    bad = pg.sql("insert into crm_accompaniment_chats (person_id, chat_id, role, linked_by) "
                 f"values ('{ids['boris']}', {C1}, 'owner', 'direct')", check=False)
    assert bad.returncode != 0
    assert "uq_crm_accompaniment_chat_owner" in bad.stderr


def test_member_is_allowed_into_an_occupied_chat(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner")
    for who in ("boris", "gleb"):
        out = _set(pg, ids[who], C1, "member")
        assert out["http"] == 200, out
        assert out["body"]["accompaniment_chat"] == {"chat_id": C1, "status": "active",
                                                     "role": "member"}
    chat = _by_chat(pg, C1)
    assert chat["status"] == "active"
    assert chat["owner"]["person_id"] == ids["anna"]
    assert sorted(m["person_id"] for m in chat["members"]) == sorted([ids["boris"], ids["gleb"]])


# ── one active chat per person ────────────────────────────────────────────

def test_relink_moves_the_person_to_the_new_chat(pg: PgCluster, ids: dict[str, str]) -> None:
    a = _set(pg, ids["anna"], C1, "owner")
    b = _set(pg, ids["anna"], C2, "owner")
    assert b["http"] == 200 and b["body"]["changed"] is True
    assert b["body"]["previous_chat_id"] == C1
    assert b["body"]["version"] == a["body"]["version"] + 1
    rows = _rows(pg)
    assert [(r["chat_id"], r["status"]) for r in rows] == [(C1, "removed"), (C2, "active")]
    assert rows[0]["removed_by"] == "seller-key" and rows[0]["removed_at"] is not None
    assert _of(pg, [ids["anna"]])[ids["anna"]]["chat_id"] == C2
    # C1 is free again: another person can own it.
    assert _set(pg, ids["boris"], C1, "owner")["http"] == 200
    # The database refuses a second active row of one person.
    bad = pg.sql("insert into crm_accompaniment_chats (person_id, chat_id, role, linked_by) "
                 f"values ('{ids['anna']}', {C3}, 'member', 'direct')", check=False)
    assert bad.returncode != 0 and "uq_crm_accompaniment_person_active" in bad.stderr


def test_unlink_removes_the_active_link(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner", title=TITLE)
    _set(pg, ids["boris"], C1, "member")
    v = _version(pg, ids["anna"])
    out = _set(pg, ids["anna"], None)
    assert out["http"] == 200 and out["body"]["changed"] is True, out
    assert out["body"]["previous_chat_id"] == C1
    assert out["body"]["accompaniment_chat"] == {"chat_id": C1, "status": "removed",
                                                 "role": "owner"}
    assert out["body"]["version"] == v + 1
    assert _events(pg)[-1]["kind"] == "accompaniment_chat_removed"
    assert _of(pg, [ids["anna"]])[ids["anna"]] == {"chat_id": C1, "title": TITLE,
                                                   "status": "removed", "role": "owner"}
    # The member stays; the chat has no owner now.
    chat = _by_chat(pg, C1)
    assert chat["owner"] is None and [m["person_id"] for m in chat["members"]] == [ids["boris"]]
    # Nothing linked any more: a second unlink is a no-op.
    again = _set(pg, ids["anna"], None)
    assert again["body"]["changed"] is False and again["body"].get("event_id") is None
    # The never-linked person reads null; role with a null chat is a bad argument.
    assert _of(pg, [ids["gleb"]])[ids["gleb"]] is None
    err = _err(pg, _set_sql(ids["anna"], None, "owner"))
    assert "22023" in err and "role is forbidden with a null chat_id" in err


def test_removed_then_relinked(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner")
    _set(pg, ids["anna"], None)
    _set(pg, ids["boris"], C1, "member")
    out = _set(pg, ids["anna"], C1, "owner")
    assert out["http"] == 200 and out["body"]["changed"] is True
    assert [(r["person_id"] == ids["anna"], r["status"]) for r in _rows(pg)] == [
        (True, "removed"), (False, "active"), (True, "active")]
    assert _of(pg, [ids["anna"]])[ids["anna"]]["status"] == "active"
    # Only removed links left → the lookup answers removed, nobody in it.
    _set(pg, ids["anna"], None)
    _set(pg, ids["boris"], None)
    assert _by_chat(pg, C1) == {"chat_id": C1, "title": None, "status": "removed",
                                "owner": None, "members": []}
    assert _by_chat(pg, C3) is None                     # never linked


def test_role_change_in_the_same_chat_is_a_change(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner", title=TITLE)
    out = _set(pg, ids["anna"], C1, "member")
    assert out["http"] == 200 and out["body"]["changed"] is True, out
    assert out["body"]["accompaniment_chat"] == {"chat_id": C1, "status": "active",
                                                 "role": "member"}
    assert _by_chat(pg, C1)["owner"] is None


def test_read_answers_the_newest_of_two_removed_links(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner")
    _set(pg, ids["anna"], None)
    _set(pg, ids["anna"], C2, "member")
    _set(pg, ids["anna"], None)
    assert _of(pg, [ids["anna"]])[ids["anna"]] == {"chat_id": C2, "title": None,
                                                   "status": "removed", "role": "member"}


def test_more_than_500_people_is_a_bad_argument(pg: PgCluster, ids: dict[str, str]) -> None:
    people = [str(uuid.uuid4()) for _ in range(501)]
    assert len(_of(pg, people[:500])) == 500
    err = _err(pg, f"select crm_accompaniment_of({_q(people)})")
    assert "22023" in err and "at most 500 person ids" in err


# ── retry, idempotency, version ───────────────────────────────────────────

def test_replay_with_the_same_key_answers_the_stored_result(
        pg: PgCluster, ids: dict[str, str]) -> None:
    key = str(uuid.uuid4())
    first = _set(pg, ids["anna"], C1, "owner", key=key, title=TITLE)
    replay = _set(pg, ids["anna"], C1, "owner", key=key, title=TITLE)
    assert replay.get("replayed") is True
    assert replay["body"] == first["body"]
    assert len(_rows(pg)) == 1 and len(_events(pg)) == 1
    # The same key with another body is refused.
    other = _set(pg, ids["anna"], C2, "owner", key=key)
    assert other["http"] == 422 and other["error"] == "IDEMPOTENCY_KEY_REUSED"


def test_new_key_after_success_is_a_no_op(pg: PgCluster, ids: dict[str, str]) -> None:
    first = _set(pg, ids["anna"], C1, "owner", title=TITLE)
    v = first["body"]["version"]
    # A stale If-Match does not matter for a no-op (checked before the version).
    again = _set(pg, ids["anna"], C1, "owner", title=TITLE, version=v - 1)
    assert again["http"] == 200 and again["body"]["changed"] is False, again
    assert again["body"]["version"] == v and again["body"].get("event_id") is None
    # No title given: the stored one is kept, still a no-op.
    assert _set(pg, ids["anna"], C1, "owner")["body"]["changed"] is False
    assert len(_events(pg)) == 1 and _version(pg, ids["anna"]) == v


def test_version_mismatch_is_refused(pg: PgCluster, ids: dict[str, str]) -> None:
    first = _set(pg, ids["anna"], C1, "owner")
    v = first["body"]["version"]
    stale = _set(pg, ids["anna"], C2, "owner", version=v - 1)
    assert stale["http"] == 412 and stale["error"] == "VERSION_MISMATCH", stale
    assert stale["details"]["version"] == v
    assert [r["chat_id"] for r in _rows(pg)] == [C1]
    ok = _set(pg, ids["anna"], C2, "owner", version=v)
    assert ok["http"] == 200 and ok["body"]["version"] == v + 1


def test_unknown_person_is_404(pg: PgCluster, ids: dict[str, str]) -> None:
    out = _set(pg, str(uuid.uuid4()), C1, "owner")
    assert out["http"] == 404 and out["error"] == "PERSON_NOT_FOUND"


# ── title ─────────────────────────────────────────────────────────────────

def test_title_is_absent_from_the_journal_and_the_stored_answer(
        pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner", title=TITLE)
    _set(pg, ids["boris"], C1, "member")
    renamed = "Сопровождение тест-2"
    out = _set(pg, ids["boris"], C1, "member", title=renamed)
    assert out["body"]["changed"] is True
    # The title is replaced on every active row of the chat, in place (no new row).
    assert {r["title"] for r in _rows(pg)} == {renamed} and len(_rows(pg)) == 2
    assert _by_chat(pg, C1)["title"] == renamed
    ev = _events(pg)
    assert [e["kind"] for e in ev] == ["accompaniment_chat_set"] * 3
    assert ev[-1]["payload"]["title_changed"] is True
    assert set(ev[0]["payload"]) <= {"chat_id", "role", "previous_chat_id", "link_id",
                                     "title_changed", "removed_link_ids"}
    journal = pg.value("select string_agg(payload::text || coalesce(body, ''), ' ') "
                       "from crm_events")
    stored = pg.value("select string_agg(response::text, ' ') from crm_idempotency")
    for text in (TITLE, renamed, "тест"):
        assert text not in journal and text not in stored
    assert "title" not in json.dumps(out["body"])
    too_long = _err(pg, _set_sql(ids["anna"], C1, "owner", title="x" * 201))
    assert "22023" in too_long and "title is longer than 200 characters" in too_long


# ── chat id form ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("chat", [-123456789, 123456789, -999999999999, 0])
def test_non_supergroup_chat_id_is_rejected(pg: PgCluster, ids: dict[str, str],
                                            chat: int) -> None:
    # The function's own argument check (22023), not the table CHECK (23514).
    refused = _err(pg, _set_sql(ids["anna"], chat, "owner"))
    assert "22023" in refused and "chat_id must be a supergroup id" in refused
    by_chat = _err(pg, f"select crm_accompaniment_by_chat({chat})")
    assert "22023" in by_chat and "chat_id must be a supergroup id" in by_chat
    direct = pg.sql("insert into crm_accompaniment_chats (person_id, chat_id, role, linked_by) "
                    f"values ('{ids['anna']}', {chat}, 'owner', 'direct')", check=False)
    assert direct.returncode != 0 and "check constraint" in direct.stderr
    assert _rows(pg) == []


# ── merge ─────────────────────────────────────────────────────────────────

def test_lookup_returns_root_ids_after_a_merge(pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["gleb"], C1, "owner")
    _set(pg, ids["boris"], C1, "member")
    _set(pg, ids["ira"], C1, "member")
    _merge(pg, ids["anna"], ids["gleb"])          # the owner merged into anna
    _merge(pg, ids["boris"], ids["ira"])          # two members become one person
    chat = _by_chat(pg, C1)
    assert chat["owner"]["person_id"] == ids["anna"]
    assert [m["person_id"] for m in chat["members"]] == [ids["boris"]]
    # The winner's card and the loser's id read the same chat.
    got = _of(pg, [ids["anna"], ids["gleb"]])
    assert got[ids["anna"]]["chat_id"] == C1 and got[ids["anna"]]["role"] == "owner"
    assert got[ids["gleb"]] == got[ids["anna"]]
    # The owner row on the merged-away person still holds the chat for anna's root.
    again = _set(pg, ids["anna"], C1, "owner")
    assert again["http"] == 200 and again["body"]["changed"] is False


def test_conflict_when_merged_people_have_different_chats(
        pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["boris"], C1, "owner")
    _set(pg, ids["vera"], C2, "owner")
    _merge(pg, ids["boris"], ids["vera"])
    got = _of(pg, [ids["boris"], ids["vera"]])
    assert got[ids["boris"]] == {"chat_id": None, "title": None, "status": "conflict",
                                 "role": None, "chat_ids": sorted([C1, C2])}
    assert got[ids["vera"]] == got[ids["boris"]]
    # A write resolves it: every active row of the closure is removed first.
    out = _set(pg, ids["boris"], C2, "member")
    assert out["http"] == 200 and out["body"]["changed"] is True, out
    assert _of(pg, [ids["boris"]])[ids["boris"]] == {"chat_id": C2, "title": None,
                                                     "status": "active", "role": "member"}
    assert sorted(_events(pg)[-1]["payload"]["removed_link_ids"]) == sorted(
        r["id"] for r in _rows(pg) if r["status"] == "removed")


def test_same_request_after_a_merge_of_two_rows_in_one_chat_is_a_no_op(
        pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner", title=TITLE)
    _set(pg, ids["gleb"], C1, "member")
    _merge(pg, ids["anna"], ids["gleb"])          # anna's closure: owner + member of C1
    v = _version(pg, ids["anna"])
    events = len(_events(pg))
    # The effective role is owner, the title matches: a no-op, even with a stale If-Match.
    again = _set(pg, ids["anna"], C1, "owner", title=TITLE, version=v - 1)
    assert again["http"] == 200 and again["body"]["changed"] is False, again
    assert again["body"]["version"] == v and again["body"]["previous_chat_id"] == C1
    assert _set(pg, ids["anna"], C1, "owner")["body"]["changed"] is False
    assert len(_events(pg)) == events and _version(pg, ids["anna"]) == v
    assert len([r for r in _rows(pg) if r["status"] == "active"]) == 2
    # Another title or the member role is a real change (and checks the version).
    stale = _set(pg, ids["anna"], C1, "owner", title="Сопровождение тест-2", version=v - 1)
    assert stale["http"] == 412, stale
    out = _set(pg, ids["anna"], C1, "member", version=v)
    assert out["http"] == 200 and out["body"]["changed"] is True, out
    assert out["body"]["accompaniment_chat"]["role"] == "member"


def test_owner_row_on_a_merged_away_person_is_not_another_owner(
        pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["gleb"], C1, "owner", title=TITLE)
    _merge(pg, ids["anna"], ids["gleb"])
    out = _set(pg, ids["anna"], C1, "owner", title="Сопровождение тест-2")
    assert out["http"] == 200 and out["body"]["changed"] is True, out
    assert _by_chat(pg, C1)["title"] == "Сопровождение тест-2"


def test_owner_and_member_merged_into_one_person_is_listed_once(
        pg: PgCluster, ids: dict[str, str]) -> None:
    _set(pg, ids["anna"], C1, "owner")
    _set(pg, ids["gleb"], C1, "member")
    _merge(pg, ids["anna"], ids["gleb"])
    chat = _by_chat(pg, C1)
    assert chat["owner"]["person_id"] == ids["anna"] and chat["members"] == [], chat


# ── privileges and the migration itself ──────────────────────────────────


# ── race ──────────────────────────────────────────────────────────────────
# No fixed sleep decides an outcome: a session that must stay open waits on the
# GATE advisory lock, held by a controller session; the controller opens it only
# after pg_stat_activity shows the intended wait of every other session
# (sessions are told apart by application_name).

GATE = 873001
GATE_WAIT = f"select pg_advisory_xact_lock_shared({GATE})"


def _psql(pg: PgCluster, statement: str, app: str) -> subprocess.Popen[str]:
    return subprocess.Popen([str(PG_BIN / "psql"), "-h", str(pg.socket_dir), "-U", "postgres",
                             "-d", pg.db, "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose",
                             "-At", "-c", statement],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**pg.env, "PGAPPNAME": app})


def _wait_for(pg: PgCluster, condition: str, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pg.value(condition) == "t":
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for: {condition}")


def _waiting(apps: tuple[str, ...], event: str) -> str:
    """True when every session of ``apps`` waits on a heavyweight lock ``event``."""
    names = ", ".join(f"'{a}'" for a in apps)
    return (f"select count(*) = {len(apps)} from pg_stat_activity "
            f"where application_name in ({names}) and wait_event_type = 'Lock' "
            f"and wait_event = '{event}'")


class _Gate:
    """A controller session holding the GATE lock until ``open()``."""

    def __init__(self, pg: PgCluster) -> None:
        self.proc = subprocess.Popen([str(PG_BIN / "psql"), "-h", str(pg.socket_dir), "-U",
                                      "postgres", "-d", pg.db, "-v", "ON_ERROR_STOP=1",
                                      "-At"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True,
                                     env={**pg.env, "PGAPPNAME": "gate"})
        self.opened = False
        self._send(f"select pg_advisory_lock({GATE});\n")
        _wait_for(pg, "select exists (select 1 from pg_locks l join pg_stat_activity s "
                      "using (pid) where s.application_name = 'gate' "
                      f"and l.locktype = 'advisory' and l.objid = {GATE} and l.granted)")

    def _send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def open(self) -> None:
        if not self.opened:
            self.opened = True
            # The unlock, then end of input: the controller session closes.
            self.proc.communicate(input=f"select pg_advisory_unlock({GATE});\n", timeout=20)

    def __enter__(self) -> _Gate:
        return self

    def __exit__(self, *exc: object) -> None:
        self.open()


def _answer(out: str) -> dict[str, Any]:
    return dict(json.loads(next(ln for ln in out.splitlines() if ln.startswith("{"))))


def test_two_owners_racing_on_one_chat_end_with_exactly_one(
        pg: PgCluster, ids: dict[str, str]) -> None:
    with _Gate(pg) as gate:
        # Session A takes anna's lock and the chat lock, then waits on the gate.
        a = _psql(pg, "begin; " + _set_sql(ids["anna"], C1, "owner") + f"; {GATE_WAIT}; commit;",
                  "race-a")
        _wait_for(pg, _waiting(("race-a",), "advisory"))
        # Session B (another person, another person lock) waits on the chat lock.
        b = _psql(pg, _set_sql(ids["boris"], C1, "owner"), "race-b")
        _wait_for(pg, _waiting(("race-b",), "advisory"))
        gate.open()
        out_a, err_a = a.communicate(timeout=20)
        out_b, err_b = b.communicate(timeout=20)
    assert a.returncode == 0 and b.returncode == 0, (err_a, err_b)
    assert _answer(out_a)["http"] == 200
    second = _answer(out_b)
    assert second["http"] == 409 and second["error"] == "ACCOMPANIMENT_CHAT_HAS_OWNER"
    owners = [r["person_id"] for r in _rows(pg) if r["role"] == "owner" and r["status"] == "active"]
    assert owners == [ids["anna"]]


def test_owner_index_violation_is_the_same_409(pg: PgCluster, ids: dict[str, str]) -> None:
    # A writer that bypasses the chat lock (a direct insert, not committed yet):
    # the function's owner check cannot see it, the index makes the function's
    # insert wait on that writer, and after its commit the function answers 409
    # instead of raising.
    with _Gate(pg) as gate:
        x = _psql(pg, "begin; insert into crm_accompaniment_chats (person_id, chat_id, role, "
                  f"linked_by) values ('{ids['boris']}', {C1}, 'owner', 'direct'); "
                  f"{GATE_WAIT}; commit;", "direct-x")
        _wait_for(pg, _waiting(("direct-x",), "advisory"))
        f = _psql(pg, _set_sql(ids["anna"], C1, "owner"), "writer-f")
        _wait_for(pg, _waiting(("writer-f",), "transactionid"))
        gate.open()
        _, err_x = x.communicate(timeout=20)
        out, err = f.communicate(timeout=20)
    assert x.returncode == 0 and f.returncode == 0, (err_x, err)
    got = _answer(out)
    assert got["http"] == 409 and got["error"] == "ACCOMPANIMENT_CHAT_HAS_OWNER", got
    assert got["details"]["owner_person_id"] == ids["boris"]
    assert [r["person_id"] for r in _rows(pg)] == [ids["boris"]]
    assert _events(pg) == [] and _version(pg, ids["anna"]) == 0


def test_person_index_violation_is_raised_not_a_409(pg: PgCluster, ids: dict[str, str]) -> None:
    # The same bypass on the person index: not the owner case, so it re-raises.
    with _Gate(pg) as gate:
        x = _psql(pg, "begin; insert into crm_accompaniment_chats (person_id, chat_id, role, "
                  f"linked_by) values ('{ids['anna']}', {C3}, 'member', 'direct'); "
                  f"{GATE_WAIT}; commit;", "direct-x")
        _wait_for(pg, _waiting(("direct-x",), "advisory"))
        f = _psql(pg, _set_sql(ids["anna"], C1, "owner"), "writer-f")
        _wait_for(pg, _waiting(("writer-f",), "transactionid"))
        gate.open()
        _, err_x = x.communicate(timeout=20)
        out, err = f.communicate(timeout=20)
    assert x.returncode == 0, err_x
    assert f.returncode != 0, out
    assert "23505" in err and "uq_crm_accompaniment_person_active" in err, err
    assert [(r["person_id"], r["chat_id"]) for r in _rows(pg)] == [(ids["anna"], C3)]
    assert _events(pg) == []


def test_two_people_swapping_chats_with_titles_do_not_deadlock(
        pg: PgCluster, ids: dict[str, str]) -> None:
    # anna owns C2, boris owns C1; each moves into the other's chat as a member
    # with a new title (the title update touches the other one's row).
    x, y = ids["anna"], ids["boris"]
    _set(pg, x, C2, "owner", title="old-2")
    _set(pg, y, C1, "owner", title="old-1")
    # Test-only: after its first row write each call waits on the gate, so both
    # are inside their writes at the same time (the window is milliseconds live).
    pg.sql("create function test_gate_873() returns trigger language plpgsql as $$ begin "
           f"perform pg_advisory_xact_lock_shared({GATE}); return null; end $$; "
           "create trigger test_gate_873 after update on crm_accompaniment_chats "
           "for each statement execute function test_gate_873()")
    try:
        with _Gate(pg) as gate:
            a = _psql(pg, _set_sql(x, C1, "member", title="A"), "swap-a")
            b = _psql(pg, _set_sql(y, C2, "member", title="B"), "swap-b")
            # Both wait on an advisory lock: the gate (inside a write) or a chat
            # lock (before the first write).
            _wait_for(pg, _waiting(("swap-a", "swap-b"), "advisory"))
            gate.open()
            out_a, err_a = a.communicate(timeout=20)
            out_b, err_b = b.communicate(timeout=20)
    finally:
        pg.sql("drop trigger if exists test_gate_873 on crm_accompaniment_chats; "
               "drop function if exists test_gate_873()")
    assert a.returncode == 0 and b.returncode == 0, (err_a, err_b)
    assert _answer(out_a)["http"] == 200 and _answer(out_b)["http"] == 200
    got = _of(pg, [x, y])
    assert (got[x]["chat_id"], got[x]["role"]) == (C1, "member")
    assert (got[y]["chat_id"], got[y]["role"]) == (C2, "member")
