"""The people linker loop, app.crm_people_linker: the real loop and SQL functions; only
what a real server cannot produce on demand (a transport failure, a garbage answer, an
endless ``more``) uses a fake RPC.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import crm_people_linker as linker, db
from app.config import settings
from tests.pgrest_harness import PG_BIN, PgCluster, PgRestStub, pg_available

BACKEND = Path(__file__).resolve().parents[1]
# Back to a fresh install: no people, linker disabled in the DB.
_RESET = ("set session_replication_role = replica; truncate crm_person_merges, crm_person_pair_decisions, "
          "crm_identity_conflict_claimants, crm_identity_conflicts, crm_person_link_events, "
          "crm_person_links, crm_person_owners, crm_person_identities, "
          "crm_person_resolve_errors, crm_people, crm_bot_users, crm_applications, "
          "crm_application_tg_binds, crm_orders, crm_order_members, "
          "crm_gifts, crm_waitlist, crm_registrations, "
          "crm_dm_messages cascade; "
          "set session_replication_role = origin; "
          "update crm_linker_state set watermark = null, last_full_at = null, "
          "last_run_at = null, last_counts = '{}'; update crm_linker_config set enabled = false;")
_ENABLE = "update crm_linker_config set enabled = true"
_COUNT_AOS = ("select (select count(*) from crm_people) + (select count(*) from crm_person_links)"
              " + (select count(*) from crm_person_identities)"
              " + (select count(*) from crm_person_link_events)")

_needs_pg = pytest.mark.skipif(not pg_available(),
                               reason="local PostgreSQL binaries unavailable")

Call = tuple[str, dict[str, Any]]


@pytest.fixture(scope="module")
def cluster(pg: PgCluster) -> PgCluster:
    return pg


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[Call]:
    """Record every people RPC (name, body), then run the real one."""
    seen: list[Call] = []
    real = db.crm_people_rpc

    async def spy(name: str, body: dict[str, Any], *, timeout: float = 15.0) -> Any:
        assert timeout == linker.RPC_TIMEOUT_S  # the batch may outlive the default 15 s
        seen.append((name, dict(body)))
        return await real(name, body, timeout=timeout)

    monkeypatch.setattr(db, "crm_people_rpc", spy)
    return seen


@pytest.fixture
def stub(cluster: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[PgRestStub]:
    cluster.sql(_RESET)
    with PgRestStub(cluster) as s:
        monkeypatch.setattr(db.settings, "postgrest_url", s.url)
        yield s


def _seed(pg: PgCluster) -> None:
    """A row in every source: a Telegram person (bot + application + bind journal +
    tg webinar + order + member + gift + DM), an e-mail-only person (web
    webinar + waitlist), a payer e-mail on a forwarded order and a typed
    e-mail equal to the Telegram person's form e-mail (a candidate), and one own
    address shared by two Telegram people (conflicting) typed at a web registration."""
    pg.sql("insert into crm_bot_users (tg_id) values (7001), (7002)")
    app = pg.value("insert into crm_applications (name, email, consent_at, tg_id, "
                   "tg_linked_at) values ('Анна', 'anna@example.com', now(), 7001, now()) "
                   "returning id").splitlines()[0]
    pg.sql("insert into crm_application_tg_binds (application_id, tg_id, outcome) "
           f"values ('{app}', 7001, 'bound')")
    pg.sql("insert into crm_registrations (event, source, tg_id) values ('webinar-1', 'tg', 7001)")
    pg.sql("insert into crm_registrations (event, source, email, consent_at) "
           "values ('webinar-1', 'web', 'vika@example.com', now()), "
           "('webinar-1', 'web', 'anna@example.com', now())")
    pg.sql("insert into crm_waitlist (name, email) values ('Вика', 'vika@example.com')")
    order = pg.value(
        "insert into crm_orders (tier, wave, name, email, phone, amount_minor, "
        "client_idempotency_key, bind_tg, application_id) values ('standard', 'early', 'А', "
        f"'anna@example.com', '', 100000, 'k-own', 7001, '{app}') returning id").splitlines()[0]
    pg.sql("insert into crm_orders (tier, wave, name, email, phone, amount_minor, "
           "client_idempotency_key, bind_tg) values ('standard', 'early', 'П', "
           "'payer@example.com', '', 100000, 'k-payer', 7002)")
    pg.sql("insert into crm_order_members (order_id, tg_id, email, added_by) "
           f"values ('{order}', 7003, null, 1)")
    pg.sql("insert into crm_gifts (tg_id, email, term_months, expires_at, granted_by) "
           "values (7004, null, 1, now() + interval '30 days', 1)")
    pg.sql("insert into crm_dm_messages (chat_tg_id, msg_id, author, text, sent_at) "
           "values (7001, 1, 'lead', 'привет', now())")
    pg.sql("insert into crm_applications (name, email, consent_at, tg_id, tg_linked_at) "
           "values ('Б', 'shared@example.com', now(), 7005, now()), "
           "('В', 'shared@example.com', now(), 7006, now())")
    pg.sql("insert into crm_registrations (event, source, email, consent_at) "
           "values ('webinar-2', 'web', 'shared@example.com', now())")


def _batches(calls: list[Call]) -> list[bool]:
    """p_full of every crm_link_batch call, in order."""
    return [bool(b["p_full"]) for n, b in calls if n == "crm_link_batch"]


# ── the env gate ──────────────────────────────────────────────────────────


# ── against the real SQL ──────────────────────────────────────────────────


@_needs_pg
async def test_db_kill_switch_off_writes_nothing_and_retries_the_full_pass(
        cluster: PgCluster, stub: PgRestStub, calls: list[Call],
        monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(cluster)
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", True)
    state = linker.LinkerState()
    res = await linker.tick(state, 0.0)
    assert res is not None and res.skipped == "disabled" and res.calls == 1
    res = await linker.tick(state, 120.0)
    assert res is not None and res.skipped == "disabled"
    # Still the full pass (it never completed), no GC under the kill switch.
    assert [n for n, _ in calls] == ["crm_link_batch", "crm_link_batch"]
    assert _batches(calls) == [True, True]
    assert cluster.value(_COUNT_AOS) == "0"
    # The owner flips the kill switch: the next tick backfills with a full pass.
    cluster.sql(_ENABLE)
    res = await linker.tick(state, 240.0)
    assert res is not None and res.full and res.complete and res.counts["linked"] > 0
    assert state.next_full_at == 240.0 + linker.FULL_EVERY_S


@_needs_pg
async def test_disable_then_enable_starts_with_a_full_pass(
        cluster: PgCluster, stub: PgRestStub, calls: list[Call]) -> None:
    _seed(cluster)
    cluster.sql(_ENABLE)
    state = linker.LinkerState(next_gc_at=float("inf"))
    res = await linker.tick(state, 0.0)
    assert res is not None and res.full and res.complete
    assert state.next_full_at == linker.FULL_EVERY_S
    # The owner flips the kill switch off: the incremental tick is skipped …
    cluster.sql("update crm_linker_config set enabled = false")
    res = await linker.tick(state, 120.0)
    assert res is not None and not res.full and res.skipped == "disabled"
    # … and back on: the next tick is the promised full pass, not in 30 min.
    cluster.sql(_ENABLE)
    res = await linker.tick(state, 240.0)
    assert res is not None and res.full and res.complete
    assert _batches(calls) == [True, False, True]
    assert state.next_full_at == 240.0 + linker.FULL_EVERY_S


@_needs_pg
async def test_loop_full_first_then_gc_then_incremental(
        cluster: PgCluster, stub: PgRestStub, calls: list[Call],
        monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(cluster)
    cluster.sql(_ENABLE)
    monkeypatch.setattr(settings, "crm_linker_enabled", True)
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", True)
    monkeypatch.setattr(linker, "INCREMENTAL_S", 0.01)
    task = asyncio.create_task(linker.linker_loop())
    try:
        for _ in range(500):
            if len(_batches(calls)) >= 3:
                break
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    names = [n for n, _ in calls]
    assert names[:2] == ["crm_link_batch", "crm_gc"]
    assert names[2:].count("crm_gc") == 0  # once a day
    assert _batches(calls)[:3] == [True, False, False]
    assert calls[0][1] == {"p_limit": linker.BATCH_LIMIT, "p_full": True}
    assert calls[1][1] == {"p_older_than": linker.GC_OLDER_THAN}
    assert int(cluster.value("select count(*) from crm_person_links")) > 0


@_needs_pg
async def test_more_repeats_bounded_and_backfill_converges(
        cluster: PgCluster, stub: PgRestStub, calls: list[Call],
        monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(cluster)
    cluster.sql(_ENABLE)
    monkeypatch.setattr(linker, "BATCH_LIMIT", 1)
    monkeypatch.setattr(linker, "MAX_CALLS", 3)
    state = linker.LinkerState(next_gc_at=float("inf"))
    res = await linker.tick(state, 0.0)
    # 1 changed link per call: stops at the cap with more=true, full stays due.
    assert res is not None and res.capped and res.calls == 3 and not res.complete
    assert _batches(calls) == [True, True, True]
    assert state.next_full_at == 0.0
    now = 0.0
    while res is not None and not res.complete:
        now += 120.0
        res = await linker.tick(state, now)
        assert now < 120.0 * 100, "the backfill never converged"
    assert res is not None and res.full and state.next_full_at == now + linker.FULL_EVERY_S
    assert all(b["p_limit"] == 1 for n, b in calls if n == "crm_link_batch")
    # A repeated full pass changes nothing.
    monkeypatch.setattr(linker, "BATCH_LIMIT", 50)
    again = await linker.run_pass(full=True)
    assert again.complete and again.calls == 1 and again.changes == 0, again.counts


@_needs_pg
async def test_busy_mutex_is_skipped_quietly(
        cluster: PgCluster, stub: PgRestStub, calls: list[Call],
        caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(cluster)
    cluster.sql(_ENABLE)
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", True)
    # Another worker holds the people mutex for the duration of the tick.
    holder = subprocess.Popen(
        [str(PG_BIN / "psql"), "-X", "-q", "-h", str(cluster.socket_dir), "-U", "postgres",
         "-d", cluster.db, "-c",
         "begin; select pg_advisory_xact_lock(hashtextextended('crm_people:mutex', 0)); "
         "select pg_sleep(3); commit;"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=cluster.env)
    try:
        for _ in range(250):
            if cluster.value("select count(*) from pg_locks where locktype = 'advisory'") != "0":
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("the mutex holder never took the lock")
        state = linker.LinkerState()
        with caplog.at_level(logging.DEBUG, logger=linker.__name__):
            res = await linker.tick(state, 0.0)
    finally:
        holder.wait(timeout=10)
    assert res is not None and res.skipped == "busy" and state.failures == 0
    assert [n for n, _ in calls] == ["crm_link_batch"]  # no GC without the mutex
    assert state.next_full_at == 0.0  # retried next tick
    assert not [r for r in caplog.records if r.levelno >= logging.INFO]
    assert cluster.value("select count(*) from crm_person_links") == "0"


# ── what a real server cannot produce on demand ───────────────────────────


def _fake_rpc(monkeypatch: pytest.MonkeyPatch, answers: list[Any]) -> list[Call]:
    seen: list[Call] = []

    async def fake(name: str, body: dict[str, Any], *, timeout: float = 15.0) -> Any:
        seen.append((name, dict(body)))
        a = answers.pop(0) if answers else {"skipped": False, "more": False}
        if isinstance(a, BaseException):
            raise a
        return a

    monkeypatch.setattr(db, "crm_people_rpc", fake)
    return seen


async def test_endless_more_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_rpc(monkeypatch, [{"skipped": False, "more": True, "linked": 50}] * 100)
    res = await linker.run_pass(full=False)
    assert res.calls == linker.MAX_CALLS == len(seen) and res.capped
    assert res.counts["linked"] == 50 * linker.MAX_CALLS


async def test_transport_and_db_errors_do_not_stop_the_loop(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    errors: list[Any] = [httpx.ConnectError("refused"),
                         db.DatabaseRequestError("database crm_link_batch: HTTP 500"),
                         ["not", "a", "dict"],
                         {"skipped": False, "more": False, "linked": 1}]
    seen = _fake_rpc(monkeypatch, errors)
    state = linker.LinkerState(next_gc_at=float("inf"))
    with caplog.at_level(logging.WARNING, logger=linker.__name__):
        assert await linker.tick(state, 0.0) is None
        assert await linker.tick(state, 1.0) is None
        assert await linker.tick(state, 2.0) is None
    assert state.failures == 3 and state.next_full_at == 0.0
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.WARNING,
                                                   logging.ERROR]
    res = await linker.tick(state, 3.0)
    assert res is not None and res.full and res.complete and state.failures == 0
    assert _batches(seen) == [True, True, True, True]
    # The loop itself survives a failing tick and keeps sleeping/ticking.
    monkeypatch.setattr(settings, "crm_linker_enabled", True)
    monkeypatch.setattr(linker, "INCREMENTAL_S", 0.0)
    boom = [httpx.ReadTimeout("slow")] * 5
    seen = _fake_rpc(monkeypatch, list(boom))
    task = asyncio.create_task(linker.linker_loop())
    for _ in range(200):
        if len(seen) >= 7:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(seen) >= 7


async def test_busy_midway_keeps_and_logs_the_counts(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _fake_rpc(monkeypatch, [{"skipped": False, "more": True, "linked": 50},
                            {"skipped": True, "reason": "busy"}])
    state = linker.LinkerState()
    with caplog.at_level(logging.INFO, logger=linker.__name__):
        res = await linker.tick(state, 0.0)
    assert res is not None and res.skipped == "busy" and res.counts["linked"] == 50
    assert "linked=50" in caplog.text and state.next_full_at == 0.0


async def test_gc_failure_is_retried_next_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", True)
    ok = {"skipped": False, "more": False}
    seen = _fake_rpc(monkeypatch, [ok, db.DatabaseRequestError("database crm_gc: HTTP 400"),
                                   ok, 0])
    state = linker.LinkerState()
    await linker.tick(state, 0.0)
    assert state.next_gc_at == 0.0
    await linker.tick(state, 120.0)
    assert state.next_gc_at == 120.0 + linker.GC_EVERY_S
    assert [n for n, _ in seen] == ["crm_link_batch", "crm_gc", "crm_link_batch", "crm_gc"]


async def test_gc_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # crm_gc has no kill-switch check of its own: so it is off by default.
    assert type(settings).model_fields["crm_linker_gc_enabled"].default is False
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", False)
    seen = _fake_rpc(monkeypatch, [])
    state = linker.LinkerState()
    for now in (0.0, 120.0, linker.GC_EVERY_S + 1):
        res = await linker.tick(state, now)
        assert res is not None and res.complete
    assert [n for n, _ in seen] == ["crm_link_batch"] * 3


async def test_gc_never_follows_a_skipped_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_linker_gc_enabled", True)
    ok = {"skipped": False, "more": False}
    seen = _fake_rpc(monkeypatch, [{"skipped": True, "reason": "disabled"},
                                   {"skipped": False, "more": True},
                                   {"skipped": True, "reason": "disabled"},
                                   {"skipped": True, "reason": "busy"},
                                   ok, 0])
    state = linker.LinkerState()
    await linker.tick(state, 0.0)    # disabled at once
    await linker.tick(state, 120.0)  # disabled after a call that held the mutex
    await linker.tick(state, 240.0)  # busy
    assert [n for n, _ in seen] == ["crm_link_batch"] * 4 and state.next_gc_at == 0.0
    await linker.tick(state, 360.0)  # held the mutex → GC right after it
    assert [n for n, _ in seen][4:] == ["crm_link_batch", "crm_gc"]
    assert state.next_gc_at == 360.0 + linker.GC_EVERY_S


async def test_logs_counts_only(monkeypatch: pytest.MonkeyPatch,
                                caplog: pytest.LogCaptureFixture) -> None:
    _fake_rpc(monkeypatch, [{"skipped": False, "more": False, "linked": 2, "errors": 1,
                             "email": "x@example.com", "tg_id": 900000001}])
    with caplog.at_level(logging.DEBUG, logger=linker.__name__):
        await linker.tick(linker.LinkerState(next_gc_at=float("inf")), 0.0)
    text = caplog.text
    assert "linked=2" in text and "errors=1" in text
    assert "example.com" not in text and "900000001" not in text
