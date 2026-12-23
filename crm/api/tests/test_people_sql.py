"""The people layer in SQL: how rows of the source tables become one person, conflicts,
merge / unmerge, pins, the kill switch and the mutex. Every test gets a fresh database.
"""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from collections.abc import Iterator

import pytest

from tests.pgrest_harness import PG_BIN, PgCluster, Server

SOURCES = (
    "crm_bot_users", "crm_applications", "crm_application_tg_binds",
    "crm_registrations", "crm_orders", "crm_order_members",
    "crm_gifts", "crm_waitlist", "crm_dm_messages",
)
CRM_TABLES = (
    "crm_people", "crm_person_identities", "crm_person_owners", "crm_person_links",
    "crm_person_link_events", "crm_identity_conflicts",
    "crm_identity_conflict_claimants", "crm_person_resolve_errors",
    "crm_linker_state", "crm_linker_config",
)
MUTEX = "select pg_advisory_xact_lock(hashtextextended('crm_people:mutex', 0));"
# Counters that must all be 0 on a pass over unchanged data.
CHANGE_KEYS = ("linked", "relinked", "refreshed", "gone", "observations",
               "owners_created", "owners_gone", "owners_changed", "conflicts_opened",
               "claimants_added")


def _run(db: PgCluster, sql: str) -> subprocess.CompletedProcess[str]:
    return db.sql(sql, check=False)


def _psql(db: PgCluster, sql: str) -> str:
    out = _run(db, sql)
    if out.returncode != 0:
        raise AssertionError(f"psql failed: {out.stderr}")
    return out.stdout.strip()


def _migrate(db: PgCluster, sql: str) -> str:
    return _psql(db, sql)


def _batch(db: PgCluster, *, full: bool = True, limit: int = 1000) -> dict:
    raw = _psql(db, "begin; "
                    f"select public.crm_link_batch({limit}, {str(full).lower()}); commit;")
    return json.loads(raw.splitlines()[-1])


def _changes(res: dict) -> dict:
    return {k: res[k] for k in CHANGE_KEYS if res.get(k)}


def _enable(db: PgCluster) -> None:
    _psql(db, "update public.crm_linker_config set enabled = true;")


def _person(db: PgCluster, table: str, sid: str) -> str:
    return _psql(db, f"select public.crm_person_root(person_id) from public.crm_person_links "
                     f"where source_table = '{table}' and source_id = '{sid}';")


def _rule(db: PgCluster, table: str, sid: str) -> str:
    return _psql(db, f"select rule from public.crm_person_links "
                     f"where source_table = '{table}' and source_id = '{sid}';")


def _tg_owner(db: PgCluster, tg: int) -> str:
    return _psql(db, "select public.crm_person_root(person_id) from public.crm_person_owners "
                     f"where kind = 'tg_id' and value = '{tg}';")


# ── fixtures: real source rows ────────────────────────────────────────────


def _bot(db: PgCluster, tg: int) -> str:
    _psql(db, f"insert into crm_bot_users (tg_id) values ({tg});")
    return str(tg)


def _app(db: PgCluster, email: str, tg: int | None = None) -> str:
    tg_sql = "null, null" if tg is None else f"{tg}, now()"
    return _psql(db, "insert into crm_applications (name, email, consent_at, tg_id, "
                     f"tg_linked_at) values ('Анна', '{email}', now(), {tg_sql}) returning id;")


def _mk_web(db: PgCluster, email: str) -> str:
    return _psql(db, "insert into crm_registrations (event, source, email, consent_at) "
                     f"values ('webinar-1', 'web', '{email}', now()) returning id;")


def _mk_tg(db: PgCluster, tg: int) -> str:
    return _psql(db, "insert into crm_registrations (event, source, tg_id) "
                     f"values ('webinar-1', 'tg', {tg}) returning id;")


def _order(db: PgCluster, email: str, *, bind_tg: int | None = None,
           application_id: str | None = None) -> str:
    bind = "null" if bind_tg is None else str(bind_tg)
    app = "null" if application_id is None else f"'{application_id}'"
    return _psql(db, "insert into crm_orders (tier, wave, name, email, phone, amount_minor, "
                     "client_idempotency_key, bind_tg, application_id) values ('standard', "
                     f"'early', 'Плательщик', '{email}', '', 100000, '{uuid.uuid4()}', {bind}, "
                     f"{app}) returning id;")


def _member(db: PgCluster, order_id: str, *, tg: int | None = None,
            email: str | None = None) -> str:
    tg_sql = "null" if tg is None else str(tg)
    em = "null" if email is None else f"'{email}'"
    return _psql(db, "insert into crm_order_members (order_id, tg_id, email, added_by) "
                     f"values ('{order_id}', {tg_sql}, {em}, 1) returning id;")


def _gift(db: PgCluster, *, tg: int | None = None, email: str | None = None) -> str:
    tg_sql = "null" if tg is None else str(tg)
    em = "null" if email is None else f"'{email}'"
    return _psql(db, "insert into crm_gifts (tg_id, email, term_months, expires_at, "
                     f"granted_by) values ({tg_sql}, {em}, 1, now() + interval '30 days', 1) "
                     "returning id;")


def _waitlist(db: PgCluster, email: str) -> str:
    return _psql(db, "insert into crm_waitlist (name, email) "
                     f"values ('Вика', '{email}') returning id;")


def _dm(db: PgCluster, chat: int, msg: int) -> None:
    _psql(db, "insert into crm_dm_messages (chat_tg_id, msg_id, author, text, sent_at) "
              f"values ({chat}, {msg}, 'lead', 'привет', now());")


def _seed_all_sources(db: PgCluster) -> None:
    """At least one row in every source table."""
    _bot(db, 7001)
    app = _app(db, "seed@example.com", tg=7001)
    _psql(db, "insert into crm_application_tg_binds (application_id, tg_id, outcome) "
              f"values ('{app}', 7001, 'bound');")
    _mk_tg(db, 7002)
    order = _order(db, "seed@example.com", application_id=app)
    _member(db, order, tg=7003)
    _gift(db, tg=7004)
    _waitlist(db, "wl-seed@example.com")
    _dm(db, 7005, 1)


# ── databases ─────────────────────────────────────────────────────────────


@pytest.fixture
def db(server: Server) -> Iterator[PgCluster]:
    cluster = server.database()
    yield cluster
    cluster.close()


# ── isolation ─────────────────────────────────────────────────────────────


# ── kill switch and mutex ─────────────────────────────────────────────────


def test_disabled_linker_writes_nothing(db: PgCluster) -> None:
    _seed_all_sources(db)
    _psql(db, "update public.crm_linker_config set enabled = false;")
    res = _batch(db)
    assert res == {"skipped": True, "reason": "disabled"}
    assert _psql(db, "select count(*) from public.crm_people;") == "0"


def test_second_concurrent_batch_is_skipped(db: PgCluster) -> None:
    _seed_all_sources(db)
    _enable(db)
    holder = subprocess.Popen(
        [str(PG_BIN / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", db.socket_dir,
         "-U", "postgres", "-d", db.db],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    assert holder.stdin is not None
    try:
        holder.stdin.write(f"begin; {MUTEX}\n")
        holder.stdin.flush()
        for _ in range(100):
            held = _psql(db, "select count(*) from pg_locks where locktype = 'advisory' "
                             "and granted;")
            if held != "0":
                break
            time.sleep(0.05)
        assert held != "0", "the holder never took the mutex"
        assert _batch(db) == {"skipped": True, "reason": "busy"}
        assert _psql(db, "select count(*) from public.crm_person_links;") == "0"
    finally:
        holder.stdin.write("commit;\n")
        holder.stdin.close()
        holder.wait(timeout=10)
    assert _batch(db)["linked"] > 0


# ── Linking rules ─────────────────────────────────────────────────────────────


def test_row_tg_one_person_per_telegram(db: PgCluster) -> None:
    _enable(db)
    _bot(db, 101)
    app = _app(db, "a@example.com", tg=101)
    mk = _mk_tg(db, 101)
    _dm(db, 101, 1)
    _dm(db, 101, 2)
    _batch(db)
    p = _tg_owner(db, 101)
    assert p
    for table, sid in (("crm_bot_users", "101"), ("crm_applications", app),
                       ("crm_registrations", mk), ("crm_dm_messages", "101")):
        assert _person(db, table, sid) == p, table
        assert _rule(db, table, sid) == "row_tg"
    # One link per chat, not per message.
    assert _psql(db, "select count(*) from public.crm_person_links "
                     "where source_table = 'crm_dm_messages';") == "1"
    assert _psql(db, "select basis from public.crm_person_owners where value = '101';") \
        == "verified_tg"


def test_via_application_and_bind_tg_wins(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "b@example.com", tg=201)
    own_order = _order(db, "b@example.com", application_id=app)
    friend_order = _order(db, "b@example.com", application_id=app, bind_tg=202)
    member = _member(db, own_order, email="colleague@example.com")
    _batch(db)
    p_app = _person(db, "crm_applications", app)
    assert _rule(db, "crm_orders", own_order) == "via_application"
    assert _person(db, "crm_orders", own_order) == p_app
    assert _rule(db, "crm_orders", friend_order) == "row_tg"
    assert _person(db, "crm_orders", friend_order) == _tg_owner(db, 202) != p_app
    # A member row without tg / application is NOT the order's person.
    assert _rule(db, "crm_order_members", member) == "email_person"
    assert _person(db, "crm_order_members", member) != p_app


def test_payer_email_is_not_a_key(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "parent@example.com", tg=301)
    # The child bound the order; the e-mail is the parent's (payer).
    child = _order(db, "parent@example.com", bind_tg=302)
    # A loose order with the same e-mail and no tg / application.
    loose = _order(db, "parent@example.com")
    _batch(db)
    parent = _person(db, "crm_applications", app)
    assert _person(db, "crm_orders", child) == _tg_owner(db, 302) != parent
    assert _rule(db, "crm_orders", loose) == "row_only"
    assert _person(db, "crm_orders", loose) != parent
    assurances = _psql(db, "select string_agg(distinct assurance, ',') from "
                           "public.crm_person_identities where source_table = 'crm_orders' "
                           "and kind = 'email';")
    assert assurances == "payer"


def test_order_email_own_by_application(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "Own@Example.COM", tg=311)
    order = _order(db, "own@example.com", application_id=app, bind_tg=311)
    _batch(db)
    row = _psql(db, "select assurance, evidence, value from public.crm_person_identities "
                    f"where source_table = 'crm_orders' and source_id = '{order}' "
                    "and kind = 'email';")
    assert row == "own|order_own|own@example.com"


def test_forwarded_order_link_keeps_the_payer_email(db: PgCluster) -> None:
    _enable(db)
    alice = _app(db, "alice@example.com", tg=321)
    wl = _waitlist(db, "alice@example.com")
    # Alice's own order, forwarded unpaid: Bob binds it.
    order = _order(db, "alice@example.com", application_id=alice, bind_tg=322)
    _batch(db)
    row = _psql(db, "select assurance from public.crm_person_identities "
                    f"where source_table = 'crm_orders' and source_id = '{order}' "
                    "and kind = 'email';")
    assert row == "payer"
    assert _person(db, "crm_orders", order) == _tg_owner(db, 322)
    # Bob does not make Alice's address «shared»: her waitlist row keeps it.
    assert _rule(db, "crm_waitlist", wl) == "email_person"
    assert _psql(db, "select count(*) from public.crm_identity_conflicts "
                     "where reason = 'shared_email';") == "0"


def test_typed_email_never_joins_a_telegram_person(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "c@example.com", tg=401)
    wl = _waitlist(db, "c@example.com")
    mk = _mk_web(db, "C@example.com")
    _batch(db)
    tg_person = _person(db, "crm_applications", app)
    assert _rule(db, "crm_waitlist", wl) == "email_person"
    assert _person(db, "crm_waitlist", wl) != tg_person
    # Rows without tg sharing the typed address form ONE e-mail-only person.
    assert _person(db, "crm_registrations", mk) == _person(db, "crm_waitlist", wl)
    # ... and the pair is a candidate for the owner, not a merge.
    row = _psql(db, "select reason, status, (select count(*) from "
                    "public.crm_identity_conflict_claimants k where k.conflict_id = c.id) "
                    "from public.crm_identity_conflicts c where value = 'c@example.com';")
    assert row == "email_candidate|open|2"
    # No automatic e-mail ownership exists at all.
    assert _psql(db, "select count(*) from public.crm_person_owners where kind = 'email';") \
        == "0"


def test_email_correction_leaves_the_old_email_person(db: PgCluster) -> None:
    # , decided from scratch: a row whose address changed must not
    # stay with the person of its old address through its own old link.
    _enable(db)
    a = _mk_web(db, "old@example.com")
    b = _waitlist(db, "old@example.com")
    _batch(db)
    p = _person(db, "crm_registrations", a)
    assert _person(db, "crm_waitlist", b) == p
    _psql(db, f"update crm_registrations set email = 'new@example.com' "
              f"where id = '{a}';")
    res = _batch(db)
    assert res["relinked"] == 1
    assert _person(db, "crm_registrations", a) != p
    assert _rule(db, "crm_registrations", a) == "email_person"
    assert _person(db, "crm_waitlist", b) == p
    assert _changes(_batch(db)) == {}


def test_email_person_candidate_must_carry_the_address_now(db: PgCluster) -> None:
    # x's observation of q@ is stale (the source now says r@): a row decided
    # before x in the same pass must not join x's person through it.
    _enable(db)
    x = _waitlist(db, "q@example.com")
    _batch(db)
    px = _person(db, "crm_waitlist", x)
    _psql(db, f"update crm_waitlist set email = 'r@example.com' where id = '{x}';")
    y = _mk_web(db, "q@example.com")  # prio 3: decided before the waitlist
    _batch(db)
    assert _rule(db, "crm_registrations", y) == "email_person"
    assert _person(db, "crm_registrations", y) != px
    assert _person(db, "crm_waitlist", x) not in (px, _person(db, "crm_registrations",
                                                                  y))
    assert _changes(_batch(db)) == {}


def test_email_owner_only_when_verified_or_manual(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "d@example.com", tg=501)
    _batch(db)
    p = _person(db, "crm_applications", app)
    _psql(db, "insert into public.crm_person_owners (kind, value, person_id, basis) "
              f"values ('email', 'd@example.com', '{p}', 'manual');")
    wl = _waitlist(db, "d@example.com")
    _batch(db)
    assert _rule(db, "crm_waitlist", wl) == "email_owner"
    assert _person(db, "crm_waitlist", wl) == p


def test_pinned_link_is_never_overridden(db: PgCluster) -> None:
    _enable(db)
    wl = _waitlist(db, "e@example.com")
    _bot(db, 601)
    _batch(db)
    target = _tg_owner(db, 601)
    _psql(db, f"update public.crm_person_links set person_id = '{target}', pinned = true, "
              f"rule = 'pinned' where source_table = 'crm_waitlist' and source_id = '{wl}';")
    res = _batch(db)
    assert _changes(res) == {}
    assert _person(db, "crm_waitlist", wl) == target
    assert _rule(db, "crm_waitlist", wl) == "pinned"


def test_member_via_application_counts_for_the_conflict(db: PgCluster) -> None:
    _enable(db)
    app1 = _app(db, "first@example.com", tg=661)
    order = _order(db, "first@example.com", application_id=app1)
    # The founder adds a member row for app1's person with x@, no tg.
    _member(db, order, email="x@example.com")
    _psql(db, f"update crm_order_members set application_id = '{app1}';")
    _app(db, "x@example.com", tg=662)
    wl = _waitlist(db, "x@example.com")
    _batch(db)
    # x@ stands for two Telegram people → conflicting → no positive rule.
    assert _rule(db, "crm_waitlist", wl) == "row_only"
    assert _psql(db, "select reason from public.crm_identity_conflicts "
                     "where value = 'x@example.com';") == "shared_email"
    # Claimants: the two Telegram people only, not the waitlist row's
    # throwaway row_only person.
    claimants = _psql(db, "select public.crm_person_root(k.person_id) from "
                          "public.crm_identity_conflict_claimants k join "
                          "public.crm_identity_conflicts c on c.id = k.conflict_id "
                          "where c.value = 'x@example.com' order by 1;").splitlines()
    assert sorted(claimants) == sorted([_tg_owner(db, 661), _tg_owner(db, 662)])
    assert _person(db, "crm_waitlist", wl) not in claimants
    assert _changes(_batch(db)) == {}


def test_broken_email_never_blocks_the_tg_link(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, ("x" * 260) + "@example.com", tg=671)
    wl = _waitlist(db, "we*ird@example.com")
    res = _batch(db)
    assert res["errors"] == 0
    assert _person(db, "crm_applications", app) == _tg_owner(db, 671)
    assert _rule(db, "crm_waitlist", wl) == "row_only"
    assert _psql(db, "select count(*) from public.crm_person_identities "
                     "where kind = 'email';") == "0"


def test_row_only_for_weak_rows(db: PgCluster) -> None:
    _enable(db)
    order = _order(db, "x@example.com")
    m = _psql(db, "insert into crm_order_members (order_id, tg_username, added_by) "
                  f"values ('{order}', 'handle_only', 1) returning id;")
    _batch(db)
    assert _rule(db, "crm_order_members", m) == "row_only"
    assert _rule(db, "crm_orders", order) == "row_only"
    assert _person(db, "crm_order_members", m) != _person(db, "crm_orders", order)


def test_founder_tg_basis_upgrades_on_bot_start(db: PgCluster) -> None:
    _enable(db)
    _gift(db, tg=651)
    _batch(db)
    assert _psql(db, "select basis from public.crm_person_owners where value = '651';") \
        == "founder_tg"
    _bot(db, 651)
    _batch(db)
    assert _psql(db, "select basis from public.crm_person_owners where value = '651';") \
        == "verified_tg"
    # The only verified row goes away → back to founder_tg (send gate: no /start).
    _psql(db, "delete from crm_bot_users where tg_id = 651;")
    res = _batch(db)
    assert res["owners_changed"] == 1
    assert _psql(db, "select basis from public.crm_person_owners where value = '651';") \
        == "founder_tg"


# ── conflicts ─────────────────────────────────────────────────────────────


def test_third_claimant_joins_the_same_conflict(db: PgCluster) -> None:
    _enable(db)
    _app(db, "shared@example.com", tg=701)
    _app(db, "shared@example.com", tg=702)
    _batch(db)
    first = _psql(db, "select id from public.crm_identity_conflicts "
                      "where value = 'shared@example.com' and status = 'open';")
    assert first and "\n" not in first
    _app(db, "shared@example.com", tg=703)
    res = _batch(db, full=False)
    assert res["claimants_added"] == 1
    again = _psql(db, "select string_agg(id::text || ':' || reason, ',') from "
                      "public.crm_identity_conflicts where value = 'shared@example.com';")
    assert again == f"{first}:shared_email"
    claimants = _psql(db, "select count(*) from public.crm_identity_conflict_claimants "
                          f"where conflict_id = {first};")
    assert claimants == "3"


def test_conflicting_address_is_excluded_from_positive_rules(db: PgCluster) -> None:
    _enable(db)
    _app(db, "two@example.com", tg=711)
    _app(db, "two@example.com", tg=712)
    wl = _waitlist(db, "two@example.com")
    mk = _mk_web(db, "two@example.com")
    _batch(db)
    assert _rule(db, "crm_waitlist", wl) == "row_only"
    assert _rule(db, "crm_registrations", mk) == "row_only"
    assert _person(db, "crm_waitlist", wl) != _person(db, "crm_registrations", mk)


# ── relink, retraction, idempotency ───────────────────────────────────────


def test_application_bind_relinks_unchanged_order(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "f@example.com")
    order = _order(db, "f@example.com", application_id=app)
    _batch(db)
    email_person = _person(db, "crm_applications", app)
    assert _person(db, "crm_orders", order) == email_person
    assert _rule(db, "crm_applications", app) == "email_person"
    # The bot binds the APPLICATION; the order row is not touched.
    _psql(db, f"update crm_applications set tg_id = 801, tg_linked_at = now() "
              f"where id = '{app}';")
    res = _batch(db, full=False)
    assert res["relinked"] >= 2
    tg_person = _tg_owner(db, 801)
    assert tg_person != email_person
    assert _person(db, "crm_applications", app) == tg_person
    assert _person(db, "crm_orders", order) == tg_person
    assert _rule(db, "crm_orders", order) == "via_application"
    events = _psql(db, "select reason from public.crm_person_link_events where "
                       f"source_table = 'crm_orders' and source_id = '{order}' order by id;")
    assert events.splitlines() == ["new", "relinked"]


def test_tg_ownership_retracted_when_tg_leaves_all_rows(db: PgCluster) -> None:
    _enable(db)
    order = _order(db, "g@example.com", bind_tg=901)
    _batch(db)
    old = _tg_owner(db, 901)
    # A forwarded unpaid order link rebinds the order to a friend.
    _psql(db, f"update crm_orders set bind_tg = 902, updated_at = now() where id = '{order}';")
    res = _batch(db)
    assert res["owners_gone"] == 1
    assert _tg_owner(db, 901) == ""
    assert _person(db, "crm_orders", order) == _tg_owner(db, 902) != old
    ev = _psql(db, "select reason from public.crm_person_link_events where "
                   "source_table = 'crm_person_owners' and source_id = 'tg_id:901';")
    assert ev == "source_gone"
    # The old tg comes back on its own: a NEW person, not the phantom.
    _bot(db, 901)
    _batch(db)
    assert _tg_owner(db, 901) not in ("", old)


def test_removed_source_row_is_gone(db: PgCluster) -> None:
    _enable(db)
    order = _order(db, "h@example.com")
    member = _member(db, order, tg=951)
    _batch(db)
    _psql(db, f"update crm_order_members set removed_at = now() where id = '{member}';")
    res = _batch(db)
    assert res["gone"] == 1 and res["owners_gone"] == 1
    assert _person(db, "crm_order_members", member) == ""
    assert _psql(db, "select count(*) from public.crm_person_identities where "
                     f"source_id = '{member}' and retracted_at is null;") == "0"


def test_second_full_pass_changes_nothing(db: PgCluster) -> None:
    _enable(db)
    _seed_all_sources(db)
    app = _app(db, "i@example.com")
    _order(db, "i@example.com", application_id=app)
    _app(db, "j@example.com", tg=1001)
    _app(db, "j@example.com", tg=1002)
    _waitlist(db, "j@example.com")
    _waitlist(db, "i@example.com")
    _gift(db, email="gift@example.com")
    _mk_web(db, "gift@example.com")
    first = _batch(db)
    assert first["linked"] > 0 and first["errors"] == 0
    second = _batch(db)
    assert _changes(second) == {}, second
    third = _batch(db, full=False)
    assert _changes(third) == {}, third
    # Every source row has exactly one link.
    n_links = int(_psql(db, "select count(*) from public.crm_person_links;"))
    assert n_links == first["linked"]
    # A deleted row frees its address in the SAME pass: the next pass is quiet.
    _psql(db, "delete from crm_applications where tg_id = 1002;")
    fourth = _batch(db)
    assert fourth["gone"] == 1
    fifth = _batch(db)
    assert _changes(fifth) == {}, fifth


def test_limit_stops_and_resumes(db: PgCluster) -> None:
    _enable(db)
    for i in range(5):
        _bot(db, 1100 + i)
    res = _batch(db, limit=2)
    assert res["linked"] == 2 and res["more"] is True
    while res["more"]:
        res = _batch(db, limit=2)
    assert _psql(db, "select count(*) from public.crm_person_links;") == "5"


# ── errors ────────────────────────────────────────────────────────────────


def test_row_error_is_journaled_and_batch_continues(db: PgCluster) -> None:
    _enable(db)
    bad = _app(db, "bad@example.com")
    good = _app(db, "ok@example.com", tg=1201)
    # Fault injection (test only): writing this row's link fails.
    _psql(db, "create function public.t_fail() returns trigger language plpgsql as $$ begin "
              f"if new.source_id = '{bad}' then raise exception 'injected' "
              "using errcode = '23514'; end if; return new; end $$; "
              "create trigger t_fail before insert on public.crm_person_links "
              "for each row execute function public.t_fail();")
    res = _batch(db)
    assert res["errors"] == 1
    assert _person(db, "crm_applications", good)
    assert _person(db, "crm_applications", bad) == ""
    row = _psql(db, "select stage, sqlstate, attempts, resolved_at is null, message from "
                    f"public.crm_person_resolve_errors where source_id = '{bad}';")
    assert row == "link|23514|1|t|injected"
    # The failed row's observations were rolled back with it.
    assert _psql(db, "select count(*) from public.crm_person_identities "
                     f"where source_id = '{bad}';") == "0"
    _batch(db)
    assert _psql(db, "select attempts from public.crm_person_resolve_errors "
                     f"where source_id = '{bad}';") == "2"
    # The cause is gone → the error closes on the next pass.
    _psql(db, "drop trigger t_fail on public.crm_person_links;")
    _batch(db)

    assert _psql(db, "select resolved_at is not null from public.crm_person_resolve_errors "
                     f"where source_id = '{bad}';") == "t"
    assert _person(db, "crm_applications", bad)


# ── root ──────────────────────────────────────────────────────────────────


def test_person_root_follows_merges_and_rejects_cycles(db: PgCluster) -> None:
    a = _psql(db, "insert into public.crm_people default values returning id;")
    b = _psql(db, f"insert into public.crm_people (merged_into) values ('{a}') returning id;")
    assert _psql(db, f"select public.crm_person_root('{b}');") == a
    _psql(db, f"update public.crm_people set merged_into = '{b}' where id = '{a}';")
    out = _run(db, f"select public.crm_person_root('{a}');")
    assert out.returncode != 0 and "cycl" in out.stderr


# ── rollback ──────────────────────────────────────────────────────────────


# ── Manual merges, pair decisions, pins, GC, read API ────────


def _rpc(db: PgCluster, sql: str) -> dict:
    """``select <rpc>`` as service_role (the backend's key) → its jsonb."""
    raw = _psql(db, f"begin; select {sql}; commit;")
    return json.loads(raw.splitlines()[-1])


def _merge(db: PgCluster, winner: str, loser: str) -> dict:
    return _rpc(db, f"public.crm_person_merge('{winner}', '{loser}', 'owner:1', 'test')")


def _unmerge(db: PgCluster, merge_id: int) -> dict:
    return _rpc(db, f"public.crm_person_unmerge({merge_id}, 'owner:1')")


def _links_of(db: PgCluster, person: str) -> list[str]:
    return _psql(db, "select source_table || ':' || source_id from public.crm_person_links "
                     f"where person_id = '{person}' "
                     "order by source_table || ':' || source_id collate \"C\";").splitlines()


def _sources_md5(db: PgCluster) -> dict[str, str]:
    """Every source row, byte for byte."""
    return {t: _psql(db, f"select md5(coalesce(string_agg(x::text, '|' order by x::text), '')) "
                         f"from public.{t} x;") for t in SOURCES}


def _two_people(db: PgCluster) -> tuple[str, str, dict[str, str]]:
    """A Telegram person (bot + application + its order) and an e-mail-only one
    (waitlist + webinar on the same address)."""
    _enable(db)
    _bot(db, 5001)
    app = _app(db, "tg@example.com", tg=5001)
    order = _order(db, "tg@example.com", application_id=app)
    wl = _waitlist(db, "mail@example.com")
    mk = _mk_web(db, "mail@example.com")
    _batch(db)
    rows = {"app": app, "order": order, "wl": wl, "mk": mk}
    return _tg_owner(db, 5001), _person(db, "crm_waitlist", wl), rows


def test_p1b_merge_moves_links_and_owners_and_journals_both_sides(db: PgCluster) -> None:
    tg_p, mail_p, rows = _two_people(db)
    before_w, before_l = _links_of(db, tg_p), _links_of(db, mail_p)
    res = _merge(db, tg_p, mail_p)
    assert res["status"] == "merged" and res["links_moved"] == 2 and res["owners_moved"] == 0
    assert _links_of(db, tg_p) == sorted(before_w + before_l)
    assert _links_of(db, mail_p) == []
    assert _person(db, "crm_waitlist", rows["wl"]) == tg_p
    assert _psql(db, f"select merged_into from public.crm_people where id = '{mail_p}';") == tg_p
    assert _psql(db, "select string_agg(version::text, ',' order by id = "
                     f"'{tg_p}') from public.crm_people where id in ('{tg_p}', '{mail_p}');") \
        == "2,2"
    j = json.loads(_psql(db, "select jsonb_build_object('w', before_winner, 'l', before_loser, "
                             "'c', changes) from public.crm_person_merges "
                             f"where id = {res['merge_id']};"))
    assert sorted(f"{x['source_table']}:{x['source_id']}" for x in j["w"]["links"]) == before_w
    assert sorted(f"{x['source_table']}:{x['source_id']}" for x in j["l"]["links"]) == before_l
    assert j["w"]["owners"] == [{"kind": "tg_id", "value": "5001", "basis": "verified_tg"}]
    assert {x["source_id"] for x in j["c"]["links"]} == {rows["wl"], rows["mk"]}
    assert all(x["source_fp"] for x in j["c"]["links"])
    assert _psql(db, "select count(*) from public.crm_person_link_events "
                     "where reason = 'merge';") == "2"


def test_p1b_linker_after_merge_changes_nothing_and_unmerge_is_exact(db: PgCluster) -> None:
    # The merge moves a via_application order too: its fingerprint must not
    # depend on the person, or the next pass would make the merge irreversible.
    tg_p, mail_p, rows = _two_people(db)
    other = _app(db, "other@example.com")
    o_order = _order(db, "other@example.com", application_id=other)
    _batch(db)
    other_p = _person(db, "crm_applications", other)
    assert _rule(db, "crm_orders", o_order) == "via_application"
    m1 = _merge(db, tg_p, mail_p)
    m2 = _merge(db, tg_p, other_p)
    assert _changes(_batch(db)) == {}
    assert _changes(_batch(db, full=False)) == {}
    assert _person(db, "crm_orders", o_order) == tg_p
    # LIFO: the earlier merge waits for the later one.
    ref = _unmerge(db, m1["merge_id"])
    assert ref["status"] == "refused"
    assert ref["reasons"] == [{"code": "later_merge", "merge_id": m2["merge_id"]}]
    undo = _unmerge(db, m2["merge_id"])
    assert undo["status"] == "undone" and undo["links_returned"] == 2
    assert _links_of(db, other_p) == sorted([f"crm_applications:{other}",
                                             f"crm_orders:{o_order}"])
    undo = _unmerge(db, m1["merge_id"])
    assert undo["status"] == "undone" and undo["kept_on_winner"] == []
    assert _person(db, "crm_waitlist", rows["wl"]) == mail_p
    assert _psql(db, f"select merged_into is null from public.crm_people where id = '{mail_p}';") \
        == "t"
    assert _unmerge(db, m1["merge_id"])["reasons"] == [{"code": "already_undone"}]
    # Back to the linker's own decisions: nothing to change.
    assert _changes(_batch(db)) == {}


def test_p1b_unmerge_refused_when_a_moved_link_changed(db: PgCluster) -> None:
    tg_p, mail_p, rows = _two_people(db)
    m = _merge(db, tg_p, mail_p)
    # The waitlist row's address is corrected after the merge.
    _psql(db, f"update crm_waitlist set email = 'fixed@example.com' where id = '{rows['wl']}';")
    _batch(db)
    state = _psql(db, "select count(*), string_agg(person_id::text, ',' order by source_id) "
                      "from public.crm_person_links;")
    res = _unmerge(db, m["merge_id"])
    assert res["status"] == "refused"
    assert res["reasons"] == [{"code": "link_changed", "source_table": "crm_waitlist",
                               "source_id": rows["wl"]}]
    # Refused = nothing changed.
    assert _psql(db, "select count(*), string_agg(person_id::text, ',' order by source_id) "
                     "from public.crm_person_links;") == state
    assert _psql(db, f"select status from public.crm_person_merges where id = {m['merge_id']};") \
        == "merged"


def test_p1b_unmerge_keeps_links_the_winner_got_after_the_merge(db: PgCluster) -> None:
    tg_p, mail_p, _rows = _two_people(db)
    m = _merge(db, tg_p, mail_p)
    mk = _mk_tg(db, 5001)
    _batch(db)
    res = _unmerge(db, m["merge_id"])
    assert res["status"] == "undone"
    assert res["kept_on_winner"] == [{"source_table": "crm_registrations",
                                      "source_id": mk}]
    assert _person(db, "crm_registrations", mk) == tg_p


def test_p1b_merge_refusals(db: PgCluster) -> None:
    tg_p, mail_p, _rows = _two_people(db)
    assert _merge(db, tg_p, tg_p)["reasons"] == [{"code": "same_person"}]
    ghost = str(uuid.uuid4())
    assert _merge(db, tg_p, ghost)["reasons"] == [{"code": "loser_not_found"}]
    _merge(db, tg_p, mail_p)
    res = _merge(db, mail_p, tg_p)
    assert res["status"] == "refused"
    assert res["reasons"] == [{"code": "winner_not_root", "root": tg_p}]
    assert _psql(db, "select count(*) from public.crm_person_merges;") == "1"


def test_p1b_two_telegram_people_only_by_hand(db: PgCluster) -> None:
    _enable(db)
    _bot(db, 5101)
    _bot(db, 5102)
    _batch(db)
    a, b = _tg_owner(db, 5101), _tg_owner(db, 5102)
    res = _merge(db, a, b)
    assert res["owners_moved"] == 1
    assert _tg_owner(db, 5102) == a
    assert _changes(_batch(db)) == {}
    assert _unmerge(db, res["merge_id"])["status"] == "undone"
    assert _tg_owner(db, 5102) == b
    assert _changes(_batch(db)) == {}


def test_p1b_pin_and_unpin(db: PgCluster) -> None:
    tg_p, mail_p, rows = _two_people(db)
    res = _rpc(db, f"public.crm_link_pin('crm_waitlist', '{rows['wl']}', '{tg_p}', 'owner:1')")
    assert res["status"] == "pinned" and res["old_person"] == mail_p
    out = _batch(db)
    assert out["pinned"] == 1 and out["relinked"] == out["refreshed"] == 0
    # The pinned row now carries mail@ for tg_p while the webinar row keeps
    # it for mail_p: a candidate for the owner, not a link change.
    assert out["conflicts_opened"] == 1
    assert _person(db, "crm_waitlist", rows["wl"]) == tg_p
    assert _rule(db, "crm_waitlist", rows["wl"]) == "pinned"
    assert _rpc(db, "public.crm_link_pin('crm_waitlist', 'nope', "
                    f"'{tg_p}', 'owner:1')")["reasons"] == [{"code": "no_link"}]
    res = _rpc(db, f"public.crm_link_unpin('crm_waitlist', '{rows['wl']}', 'owner:1')")
    assert res["status"] == "unpinned"
    # The next pass (even incremental) decides the row from scratch again.
    out = _batch(db, full=False)
    assert out["relinked"] == 1
    assert _person(db, "crm_waitlist", rows["wl"]) == mail_p
    assert _rule(db, "crm_waitlist", rows["wl"]) == "email_person"
    ev = _psql(db, "select string_agg(reason, ',' order by id) from public.crm_person_link_events "
                   f"where source_id = '{rows['wl']}';")
    assert ev == "new,pin,unpin,relinked"


def _shared_conflict(db: PgCluster) -> tuple[str, list[str]]:
    _enable(db)
    _app(db, "pair@example.com", tg=5201)
    _app(db, "pair@example.com", tg=5202)
    _batch(db)
    cid = _psql(db, "select id from public.crm_identity_conflicts "
                    "where value = 'pair@example.com' and status = 'open';")
    return cid, sorted([_tg_owner(db, 5201), _tg_owner(db, 5202)])


def test_p1b_kept_apart_stays_closed_until_a_new_claimant(db: PgCluster) -> None:
    cid, people = _shared_conflict(db)
    res = _rpc(db, f"public.crm_conflict_resolve({cid}, 'kept_apart', null, 'owner:1')")
    assert res["status"] == "kept_apart" and res["pairs"] == 1
    assert _psql(db, "select person_a || ',' || person_b || ':' || decision "
                     "from public.crm_person_pair_decisions;") == f"{people[0]},{people[1]}:kept_apart"
    # The same two people: nothing re-opens, full or incremental.
    assert _batch(db)["conflicts_opened"] == 0
    assert _batch(db, full=False)["conflicts_opened"] == 0
    assert _psql(db, "select count(*) from public.crm_identity_conflicts "
                     "where status = 'open';") == "0"
    # A third Telegram person types the address: an undecided pair → a NEW
    # open conflict with every current claimant; the decided one stays as is.
    _app(db, "pair@example.com", tg=5203)
    out = _batch(db, full=False)
    assert out["conflicts_opened"] == 1
    row = _psql(db, "select c.id <> " + cid + ", c.reason, count(k.person_id) from "
                    "public.crm_identity_conflicts c join public.crm_identity_conflict_claimants k "
                    "on k.conflict_id = c.id where c.status = 'open' group by c.id, c.reason;")
    assert row == "t|shared_email|3"
    assert _psql(db, f"select status from public.crm_identity_conflicts where id = {cid};") \
        == "kept_apart"
    review = _rpc(db, "public.crm_review_list(10)")
    assert len(review) == 1 and len(review[0]["claimants"]) == 3
    assert review[0]["earlier"] == [{"conflict_id": int(cid), "status": "kept_apart",
                                     "resolved_at": review[0]["earlier"][0]["resolved_at"]}]


def test_p1b_dismissed_candidate_reopens_only_for_a_new_person(db: PgCluster) -> None:
    _enable(db)
    app = _app(db, "cand@example.com", tg=5301)
    _waitlist(db, "cand@example.com")
    _batch(db)
    cid = _psql(db, "select id from public.crm_identity_conflicts where value = 'cand@example.com';")
    _rpc(db, f"public.crm_conflict_resolve({cid}, 'dismissed', null, 'owner:1')")
    assert _batch(db)["conflicts_opened"] == 0
    # Another row of the SAME e-mail-only person: still decided.
    _mk_web(db, "cand@example.com")
    assert _batch(db, full=False)["conflicts_opened"] == 0
    # A gift by e-mail to a new Telegram id: a new person claims the address.
    _gift(db, tg=5302, email="cand@example.com")
    assert _batch(db, full=False)["conflicts_opened"] == 1
    assert _person(db, "crm_applications", app)


def test_p1b_conflict_resolved_by_merge(db: PgCluster) -> None:
    cid, people = _shared_conflict(db)
    bad = _rpc(db, f"public.crm_conflict_resolve({cid}, 'merged', '{uuid.uuid4()}', 'owner:1')")
    assert bad["reasons"] == [{"code": "winner_not_claimant"}]
    res = _rpc(db, f"public.crm_conflict_resolve({cid}, 'merged', '{people[0]}', 'owner:1')")
    assert res["status"] == "merged" and len(res["merge_ids"]) == 1
    assert _tg_owner(db, 5201) == _tg_owner(db, 5202) == people[0]
    assert _psql(db, "select conflict_id from public.crm_person_merges;") == cid
    assert _batch(db)["conflicts_opened"] == 0
    again = _rpc(db, f"public.crm_conflict_resolve({cid}, 'kept_apart', null, 'owner:1')")
    assert again["reasons"] == [{"code": "not_open", "conflict_status": "merged"}]


def test_p1b_gc_deletes_only_unreferenced_people(db: PgCluster) -> None:
    _enable(db)
    # (1) a row whose source is gone; (2) conflict claimants; (3) merge sides.
    gone = _waitlist(db, "gone@example.com")
    _app(db, "gc@example.com", tg=5401)
    _app(db, "gc@example.com", tg=5402)
    tg_p, mail_p, _rows = _two_people(db)
    _batch(db)
    p_gone = _person(db, "crm_waitlist", gone)
    _psql(db, f"delete from crm_waitlist where id = '{gone}';")
    _batch(db)
    m = _merge(db, tg_p, mail_p)
    _unmerge(db, m["merge_id"])
    orphan = _psql(db, "insert into public.crm_people default values returning id;")
    everyone = set(_psql(db, "select id from public.crm_people;").splitlines())
    _psql(db, "update public.crm_people set created_at = now() - interval '2 days';")
    # The gone row's person is still named by a recent source_gone event.
    assert _rpc(db, "public.crm_gc('1 day')") == 1
    left = set(_psql(db, "select id from public.crm_people;").splitlines())
    assert left == everyone - {orphan}
    assert p_gone in left
    # Events older than 90 days no longer protect it; the others still have
    # links, ownerships, claims, merges.
    _psql(db, "update public.crm_person_link_events set at = now() - interval '91 days';")
    assert _rpc(db, "public.crm_gc('1 day')") == 1
    assert p_gone not in set(_psql(db, "select id from public.crm_people;").splitlines())
    claimants = _psql(db, "select count(*) from public.crm_identity_conflict_claimants k "
                          "where not exists (select 1 from public.crm_people p "
                          "where p.id = k.person_id);")
    assert claimants == "0"
    assert {tg_p, mail_p} <= set(_psql(db, "select id from public.crm_people;").splitlines())
    # Young people are never collected.
    young = _psql(db, "insert into public.crm_people default values returning id;")
    assert _rpc(db, "public.crm_gc('1 day')") == 0
    assert young in _psql(db, "select id from public.crm_people;")


def test_source_rows_never_change(db: PgCluster) -> None:
    # The people layer never changes source rows: linker + merge + unmerge +
    # pin + GC must leave every source row byte for byte as it was.
    _seed_all_sources(db)
    tg_p, mail_p, rows = _two_people(db)
    before = _sources_md5(db)
    _batch(db)
    m = _merge(db, tg_p, mail_p)
    _batch(db)
    _rpc(db, f"public.crm_link_pin('crm_orders', '{rows['order']}', '{mail_p}', 'owner:1')")
    _rpc(db, f"public.crm_link_unpin('crm_orders', '{rows['order']}', 'owner:1')")
    _batch(db)
    _unmerge(db, m["merge_id"])
    _rpc(db, "public.crm_gc('0 seconds')")
    _batch(db)
    assert _sources_md5(db) == before


def test_p1b_manual_rpc_waits_for_the_mutex_then_gives_up(db: PgCluster) -> None:
    tg_p, mail_p, _rows = _two_people(db)
    holder = subprocess.Popen(
        [str(PG_BIN / "psql"), "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", db.socket_dir,
         "-U", "postgres", "-d", db.db],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    assert holder.stdin is not None
    try:
        holder.stdin.write(f"begin; {MUTEX}\n")
        holder.stdin.flush()
        for _ in range(100):
            if _psql(db, "select count(*) from pg_locks where locktype = 'advisory' "
                         "and granted;") != "0":
                break
            time.sleep(0.05)
        started = time.monotonic()
        out = _run(db, "begin; "
                       f"select public.crm_person_merge('{tg_p}', '{mail_p}', 'owner:1'); commit;")
        waited = time.monotonic() - started
        assert out.returncode != 0 and "lock timeout" in out.stderr, out.stderr
        assert 1.5 < waited < 5, waited
        assert _psql(db, "select count(*) from public.crm_person_merges;") == "0"
    finally:
        holder.stdin.write("commit;\n")
        holder.stdin.close()
        holder.wait(timeout=10)
    assert _merge(db, tg_p, mail_p)["status"] == "merged"


def test_p1b_incremental_pass_catches_edits_without_updated_at(db: PgCluster) -> None:
    # crm_applications / crm_waitlist have no updated_at: an e-mail
    # fix leaves activity_at as it was. The incremental pass still sees it
    # (its observation no longer matches the source), and the rows sharing the
    # old address are decided again in the same pass.
    _enable(db)
    a = _waitlist(db, "typo@example.com")
    b = _mk_web(db, "typo@example.com")
    _batch(db)
    p = _person(db, "crm_waitlist", a)
    assert _person(db, "crm_registrations", b) == p
    _psql(db, "update public.crm_linker_state set watermark = now() + interval '1 hour';")
    _psql(db, f"update crm_waitlist set email = 'right@example.com' where id = '{a}';")
    res = _batch(db, full=False)
    assert res["relinked"] == 1 and res["scanned"] == 2, res
    assert _person(db, "crm_waitlist", a) != p
    assert _person(db, "crm_registrations", b) == p
    # A rule that no longer fits the row (e-mail removed): re-selected too.
    _psql(db, f"update crm_registrations set email = null, source = 'tg', tg_id = 5501 "
              f"where id = '{b}';")
    _psql(db, "update public.crm_linker_state set watermark = now() + interval '1 hour';")
    res = _batch(db, full=False)
    assert _rule(db, "crm_registrations", b) == "row_tg"
    assert _person(db, "crm_registrations", b) == _tg_owner(db, 5501)
    # Nothing stale left: an incremental pass selects nothing.
    _psql(db, "update public.crm_linker_state set watermark = now() + interval '1 hour';")
    assert _batch(db, full=False)["scanned"] == 0


def test_p1b_batch_reads_the_sources_once(db: PgCluster) -> None:
    _seed_all_sources(db)
    _enable(db)
    for full in ("true", "false"):
        raw = _psql(db, "set track_functions = 'all'; begin; "
                        f"select public.crm_link_batch(1000, {full}); "
                        "select pg_stat_get_xact_function_calls("
                        "'public.crm_source_rows()'::regprocedure); commit;")
        assert raw.splitlines()[-1] == "1", (full, raw)
        db.close()  # the counter is the session's: the next pass needs a new one


def test_p1b_read_api(db: PgCluster) -> None:
    tg_p, mail_p, rows = _two_people(db)
    card = _rpc(db, f"public.crm_person_card('{tg_p}')")
    assert card["person_id"] == tg_p and card["merged"] is False
    assert {x["source_table"] for x in card["links"]} == {
        "crm_bot_users", "crm_applications", "crm_orders"}
    assert {"kind": "tg_id", "value": "5001"}.items() <= card["owners"][0].items()
    assert any(i["kind"] == "email" and i["value"] == "tg@example.com"
               for i in card["identities"])
    m = _merge(db, tg_p, mail_p)
    via_loser = _rpc(db, f"public.crm_person_card('{mail_p}')")
    assert via_loser["person_id"] == tg_p and via_loser["merged"] is True
    assert [x["merge_id"] for x in via_loser["merges"]] == [m["merge_id"]]
    assert _psql(db, f"select public.crm_person_card('{uuid.uuid4()}') is null;") == "t"
    assert _rpc(db, "public.crm_person_resolve('tg_id', '5001')") == {
        "person_id": tg_p, "rule": "tg_owner:verified_tg"}
    assert _rpc(db, f"public.crm_person_resolve('order_id', '{rows['order']}')") == {
        "person_id": tg_p, "rule": "via_application"}
    # A typed e-mail never resolves to a person: candidates only.
    res = _rpc(db, "public.crm_person_resolve('email', ' Mail@Example.com ')")
    assert res["person_id"] is None and res["candidates"] == [tg_p]
    health = _rpc(db, "public.crm_linker_health()")
    assert health["enabled"] is True and health["merges"] == 1 and health["open_errors"] == 0
    assert health["people"] >= 1 and health["last_full_at"]


def test_p1b_unmerge_hands_rows_decided_during_the_merge_back_to_the_linker(db: PgCluster) -> None:
    # An order bound (via its application) while the loser was
    # merged lands on the winner; after the unmerge its application is the
    # loser's again, and the next INCREMENTAL pass must move the order too.
    _enable(db)
    _bot(db, 5601)
    app = _app(db, "child@example.com")
    _batch(db)
    w, l_p = _tg_owner(db, 5601), _person(db, "crm_applications", app)
    m = _merge(db, w, l_p)
    order = _order(db, "child@example.com", application_id=app)
    _batch(db)
    assert _person(db, "crm_orders", order) == w
    res = _unmerge(db, m["merge_id"])
    assert res["kept_on_winner"] == [{"source_table": "crm_orders", "source_id": order}]
    _psql(db, "update public.crm_linker_state set watermark = now() + interval '1 hour';")
    out = _batch(db, full=False)
    assert out["relinked"] == 1, out
    assert _person(db, "crm_orders", order) == l_p
    assert _changes(_batch(db)) == {}


def test_p1b_basis_upgrade_does_not_block_unmerge(db: PgCluster) -> None:
    _enable(db)
    _gift(db, tg=5701)
    _bot(db, 5702)
    _batch(db)
    w, l_p = _tg_owner(db, 5702), _tg_owner(db, 5701)
    m = _merge(db, w, l_p)
    _bot(db, 5701)  # /start: founder_tg → verified_tg under the winner
    _batch(db)
    assert _psql(db, "select basis from public.crm_person_owners where value = '5701';") \
        == "verified_tg"
    assert _unmerge(db, m["merge_id"])["status"] == "undone"
    assert _tg_owner(db, 5701) == l_p


def test_p1b_unpinned_row_only_keeps_its_person(db: PgCluster) -> None:
    _enable(db)
    order = _order(db, "payer@example.com")
    wl = _waitlist(db, "keep@example.com")
    _batch(db)
    target = _person(db, "crm_waitlist", wl)
    _rpc(db, f"public.crm_link_pin('crm_orders', '{order}', '{target}', 'owner:1')")
    _rpc(db, f"public.crm_link_unpin('crm_orders', '{order}', 'owner:1')")
    out = _batch(db, full=False)
    assert out["relinked"] == 0 and out["refreshed"] == 1, out
    assert _rule(db, "crm_orders", order) == "row_only"
    assert _person(db, "crm_orders", order) == target


# ── ─────────────────────────────────────────


def test_p1b_after_merge_a_new_typed_email_row_never_joins_the_tg_person(db: PgCluster) -> None:
    # Invariant: «email_person ⇒ the person has no tg ownership». The merged
    # rows keep their rule, but a tg person is never the email_person candidate
    # of ANOTHER row: a new row with the address gets its own person + candidate.
    tg_p, mail_p, rows = _two_people(db)
    m = _merge(db, tg_p, mail_p)
    assert _changes(_batch(db)) == {}
    app2 = _app(db, "mail@example.com")
    out = _batch(db, full=False)
    new_p = _person(db, "crm_applications", app2)
    assert _rule(db, "crm_applications", app2) == "email_person"
    assert new_p not in (tg_p, mail_p), out
    assert out["conflicts_opened"] == 1
    # The rows the owner merged stay with the tg person (re-decided by the
    # incremental pass as carriers of the address, and by the full pass).
    assert _person(db, "crm_waitlist", rows["wl"]) == tg_p
    assert _person(db, "crm_registrations", rows["mk"]) == tg_p
    assert _changes(_batch(db)) == {}
    assert _person(db, "crm_applications", app2) == new_p
    assert _unmerge(db, m["merge_id"])["status"] == "undone"


def test_p1b_merge_into_an_email_only_winner_attracts_no_typed_email(db: PgCluster) -> None:
    # The same with the tg person as the LOSER: the e-mail-only winner now owns
    # a tg, its own rows stay, a new row with the address does not join it.
    tg_p, mail_p, rows = _two_people(db)
    m = _merge(db, mail_p, tg_p)
    assert _changes(_batch(db)) == {}
    app2 = _app(db, "mail@example.com")
    _batch(db, full=False)
    assert _person(db, "crm_applications", app2) not in (tg_p, mail_p)
    assert _person(db, "crm_waitlist", rows["wl"]) == mail_p
    assert _changes(_batch(db)) == {}
    assert _unmerge(db, m["merge_id"])["status"] == "undone"


def test_p1b_unpin_from_a_tg_person_never_leaves_an_email_person_on_it(db: PgCluster) -> None:
    _enable(db)
    _bot(db, 5901)
    wl = _waitlist(db, "solo@example.com")
    order = _order(db, "payer2@example.com")
    _batch(db)
    tg_p = _tg_owner(db, 5901)
    for table, sid in (("crm_waitlist", wl), ("crm_orders", order)):
        _rpc(db, f"public.crm_link_pin('{table}', '{sid}', '{tg_p}', 'owner:1')")
        _rpc(db, f"public.crm_link_unpin('{table}', '{sid}', 'owner:1')")
    _batch(db, full=False)
    # Decided from scratch: the tg person is no keep-target for either branch.
    mail_p = _person(db, "crm_waitlist", wl)
    assert _rule(db, "crm_waitlist", wl) == "email_person"
    assert mail_p != tg_p
    assert _rule(db, "crm_orders", order) == "row_only"
    assert _person(db, "crm_orders", order) not in (tg_p, mail_p)
    # A later row with the address joins the e-mail-only person.
    app2 = _app(db, "solo@example.com")
    _batch(db, full=False)
    assert _person(db, "crm_applications", app2) == mail_p
    assert _changes(_batch(db)) == {}


def test_p1b_unmerge_after_pin_and_unpin_restores_the_journaled_rule(db: PgCluster) -> None:
    # merge → pin → unpin → unmerge, no linker pass between: the returned link
    # carries the journaled rule (its fingerprint was computed with it).
    tg_p, mail_p, rows = _two_people(db)
    m = _merge(db, tg_p, mail_p)
    _rpc(db, f"public.crm_link_pin('crm_waitlist', '{rows['wl']}', '{tg_p}', 'owner:1')")
    _rpc(db, f"public.crm_link_unpin('crm_waitlist', '{rows['wl']}', 'owner:1')")
    assert _rule(db, "crm_waitlist", rows["wl"]) == "pinned"
    assert _unmerge(db, m["merge_id"])["status"] == "undone"
    assert _person(db, "crm_waitlist", rows["wl"]) == mail_p
    assert _rule(db, "crm_waitlist", rows["wl"]) == "email_person"
    assert _changes(_batch(db, full=False)) == {}
    assert _changes(_batch(db)) == {}


def test_p1b_moved_tg_that_comes_back_returns_to_the_merged_root(db: PgCluster) -> None:
    # Merge keeps the basis of a moved tg ownership (it may still be retracted);
    # when that tg comes back, the merge in force still holds: the merged root.
    _enable(db)
    _bot(db, 6001)
    _bot(db, 6002)
    _batch(db)
    w, l_p = _tg_owner(db, 6001), _tg_owner(db, 6002)
    m = _merge(db, w, l_p)
    _psql(db, "delete from crm_bot_users where tg_id = 6002;")
    res = _batch(db)
    assert res["gone"] == 1 and res["owners_gone"] == 1
    assert _tg_owner(db, 6002) == ""
    _bot(db, 6002)
    res = _batch(db)
    assert _tg_owner(db, 6002) == w, res
    assert _person(db, "crm_bot_users", "6002") == w
    assert res["owners_created"] == 1 and res["linked"] == 1
    assert _changes(_batch(db)) == {}
    # The same row and the same tg are back where the merge put them: exact.
    assert _unmerge(db, m["merge_id"])["status"] == "undone"
    assert _tg_owner(db, 6002) == l_p
    assert _person(db, "crm_bot_users", "6002") == l_p
    assert _changes(_batch(db)) == {}


def test_p1b_merge_of_a_kept_apart_pair_reports_the_prior_decision(db: PgCluster) -> None:
    cid, (a, b) = _shared_conflict(db)
    _rpc(db, f"public.crm_conflict_resolve({cid}, 'kept_apart', null, 'owner:1')")
    res = _merge(db, a, b)
    assert res["status"] == "merged"
    prior = res["prior_decision"]
    assert {k: prior[k] for k in ("decision", "decided_by", "conflict_id")} == {
        "decision": "kept_apart", "decided_by": "owner:1", "conflict_id": int(cid)}
    assert prior["decided_at"]
    _bot(db, 6101)
    _bot(db, 6102)
    _batch(db)
    res = _merge(db, _tg_owner(db, 6101), _tg_owner(db, 6102))
    assert res["status"] == "merged" and res["prior_decision"] is None


def test_p1b_tg_leaving_a_merged_person_frees_it_in_the_same_full_pass(db: PgCluster) -> None:
    # J looks at LIVE tg ownership – the same
    # test the full pass uses to drop an owner after both phases. Else pass 1
    # still sees the dead owner in phase 2 and pass 2 over unchanged data moves
    # the new row (no fixpoint).
    _enable(db)
    wl = _waitlist(db, "free@example.com")
    _bot(db, 6201)
    _batch(db)
    w, l_p = _person(db, "crm_waitlist", wl), _tg_owner(db, 6201)
    _merge(db, w, l_p)
    app2 = _app(db, "free@example.com")
    _batch(db)
    assert _person(db, "crm_applications", app2) != w
    _psql(db, "delete from crm_bot_users where tg_id = 6201;")
    res = _batch(db)
    assert res["owners_gone"] == 1
    # W owns no live tg now: an e-mail-only person again, the row joins it.
    assert _person(db, "crm_applications", app2) == w
    assert _changes(_batch(db)) == {}


# ── ─────────────────────────────────────────────────


def _link_snapshot(db: PgCluster) -> str:
    """Every link with its root, rule and fingerprint, plus every ownership."""
    return _psql(db, "select string_agg(x, E'\\n' order by x collate \"C\") from ("
                     "select l.source_table || ':' || l.source_id || ' '"
                     " || public.crm_person_root(l.person_id) || ' ' || l.rule"
                     " || ' ' || l.source_fp as x from public.crm_person_links l"
                     " union all select 'owner ' || o.kind || ':' || o.value || ' '"
                     " || public.crm_person_root(o.person_id) || ' ' || o.basis"
                     " from public.crm_person_owners o) s;")


def test_p1b_cleared_tg_of_a_later_row_is_retracted_before_any_decision(db: PgCluster) -> None:
    # W (waitlist, E) got the gift G (tg + F) by a merge; the tg-less B with E
    # is decided before G (prio 2 < 5). G's tg cleared: the full pass retracts
    # G's stale tg observation BEFORE deciding B, so B already sees W free of a
    # live tg and joins it in that pass; a second pass changes nothing.
    _enable(db)
    wl = _waitlist(db, "ewin@example.com")
    gift = _gift(db, tg=6301, email="fgift@example.com")
    _batch(db)
    w, g_p = _person(db, "crm_waitlist", wl), _tg_owner(db, 6301)
    _merge(db, w, g_p)
    app_b = _app(db, "ewin@example.com")
    _batch(db)
    n = _person(db, "crm_applications", app_b)
    assert n != w
    _psql(db, f"update crm_gifts set tg_id = null where id = '{gift}';")
    res = _batch(db)
    assert res["owners_gone"] == 1, res
    snap = _link_snapshot(db)
    assert _changes(_batch(db)) == {}
    assert _link_snapshot(db) == snap
    assert _person(db, "crm_applications", app_b) == w


# ── Read functions for the CRM / history readers ──────────────

_P3_FUNCS = ("crm_link_roots(jsonb)", "crm_people_tg_ids(jsonb)")


def test_p3_roots_and_tg_ids_follow_merges(db: PgCluster) -> None:
    tg_p, mail_p, rows = _two_people(db)
    late = _app(db, "late@example.com", tg=5009)  # never linked (no pass after it)
    keys = json.dumps({"crm_applications": [rows["app"], late],
                       "crm_waitlist": [rows["wl"]], "crm_orders": [rows["order"]],
                       "bogus": "not-a-list"})
    roots = _rpc(db, f"public.crm_link_roots('{keys}')")
    assert roots == {"crm_applications": {rows["app"]: tg_p},
                     "crm_waitlist": {rows["wl"]: mail_p},
                     "crm_orders": {rows["order"]: tg_p}}
    nobody = str(uuid.uuid4())
    tgs = _rpc(db, f"public.crm_people_tg_ids('{json.dumps([tg_p, mail_p, nobody])}')")
    assert tgs == {tg_p: {"person_id": tg_p, "tg_ids": [5001]},
                   mail_p: {"person_id": mail_p, "tg_ids": []},
                   nobody: {"person_id": None, "tg_ids": []}}
    # Merge: the loser's rows and its requests resolve to the winner.
    assert _merge(db, tg_p, mail_p)["status"] == "merged"
    roots = _rpc(db, f"public.crm_link_roots('{keys}')")
    assert roots["crm_waitlist"] == {rows["wl"]: tg_p}
    tgs = _rpc(db, f"public.crm_people_tg_ids('{json.dumps([mail_p])}')")
    assert tgs == {mail_p: {"person_id": tg_p, "tg_ids": [5001]}}
    # A hand-made tg owner with a non-numeric value is skipped, never an error.
    _psql(db, "insert into public.crm_person_owners (kind, value, person_id, basis) "
              f"values ('tg_id', '@anna', '{tg_p}', 'manual');")
    tgs = _rpc(db, f"public.crm_people_tg_ids('{json.dumps([tg_p])}')")
    assert tgs == {tg_p: {"person_id": tg_p, "tg_ids": [5001]}}
    # Not an object / not an array: nothing, never an error.
    assert _rpc(db, "public.crm_link_roots('[]')") == {}
    assert _rpc(db, "public.crm_people_tg_ids('{}')") == {}


def _hand_person(db: PgCluster, merged_into: str | None = None, tg: int | None = None) -> str:
    into = "null" if merged_into is None else f"'{merged_into}'"
    pid = _psql(db, f"insert into public.crm_people (merged_into) values ({into}) returning id;")
    if tg is not None:
        _psql(db, "insert into public.crm_person_owners (kind, value, person_id, basis) "
                  f"values ('tg_id', '{tg}', '{pid}', 'manual');")
    return pid


def test_p3_tg_ids_resolve_merged_people_set_based(db: PgCluster) -> None:
    # crm_people_tg_ids called crm_person_root once per merged
    # person of the whole layer for every requested person (O(merged x requested)).
    # Same answers, nested merges included, with crm_person_root at most once per
    # requested person.
    root = _hand_person(db, tg=7001)
    child = _hand_person(db, merged_into=root, tg=7002)
    grandchild = _hand_person(db, merged_into=child, tg=7003)
    _hand_person(db, merged_into=grandchild)  # a merged person without owners
    other = _hand_person(db, tg=7101)
    for i in range(30):  # unrelated merged people: never part of the answer
        _hand_person(db, merged_into=other, tg=7200 + i)
    nobody = str(uuid.uuid4())
    req = [grandchild, other, root, nobody]
    tgs = _rpc(db, f"public.crm_people_tg_ids('{json.dumps(req)}')")
    assert tgs == {grandchild: {"person_id": root, "tg_ids": [7001, 7002, 7003]},
                   root: {"person_id": root, "tg_ids": [7001, 7002, 7003]},
                   other: {"person_id": other, "tg_ids": [7101, *range(7200, 7230)]},
                   nobody: {"person_id": None, "tg_ids": []}}
    calls = _psql(db, "begin; set local track_functions = 'all'; "
                      f"select public.crm_people_tg_ids('{json.dumps(req)}') is not null; "
                      "select coalesce(pg_stat_get_xact_function_calls("
                      "'public.crm_person_root(uuid)'::regprocedure), 0); commit;")
    assert int(calls.splitlines()[-1]) <= len(req), calls
