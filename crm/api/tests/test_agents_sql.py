"""The agent registry in SQL: key issue / revoke, assignments, the journal stamp and
the metrics function. The journal rows are synthetic: each test writes exactly the events
it measures, inside its own period.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster

_MINE_F8 = "crm_agent_log, crm_agent_assignments, crm_agents"
_HEX64 = r"[0-9a-f]{64}"

# A Tuesday, 12:00 Moscow: every synthetic period starts here.
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
CTX = {"actor": "founder-key", "actor_sha8": "abcdef01"}


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.isoformat()


@pytest.fixture
def ids(pg: PgCluster) -> dict[str, str]:
    pg.sql("set session_replication_role = replica; truncate crm_agent_log, "
           "crm_agent_assignments, crm_agents cascade; set session_replication_role = origin;")
    people = fx.seed(pg)
    # The cast's DM archive (5-6.11) would be inbound / turns of the metrics:
    # every test writes the messages it measures.
    pg.sql("delete from crm_dm_messages")
    return people


# ── helpers ───────────────────────────────────────────────────────────────


def js(pg: PgCluster, sql: str) -> Any:
    res = pg.sql(sql, check=False)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip())


def q(v: Any) -> str:
    return "'" + json.dumps(v).replace("'", "''") + "'::jsonb"


def create(pg: PgCluster, name: str, **over: Any) -> dict[str, Any]:
    req = {"name": name, "owner": "alpha", "host": "app-host", "purpose": "автоответ", **over}
    return js(pg, f"select crm_agent_create({q(req)}, {q(CTX)})::text")


def issue(pg: PgCluster, agent: str, key: str, scopes: list[str] | None = None,
          **over: Any) -> dict[str, Any]:
    req = {"sha256": _sha(key),
           "scopes": ["crm:read", "crm:write", "crm:contact"] if scopes is None else scopes,
           **over}
    return js(pg, f"select crm_agent_issue_key('{agent}', {q(req)}, {q(CTX)})::text")


def assign(pg: PgCluster, agent: str, skills: list[dict[str, str]],
           overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    req = {"skills": skills, "rules": [{"ref": "rules/sales.md"}],
           "overrides": overrides or {}}
    return js(pg, f"select crm_agent_assign('{agent}', {q(req)}, {q(CTX)})::text")


def event(pg: PgCluster, person: str, kind: str, actor: str, at: datetime, *,
          actor_kind: str = "agent", payload: dict[str, Any] | None = None,
          channel: str | None = None) -> int:
    return int(pg.value(
        "insert into crm_events (person_id, kind, actor, actor_kind, payload, channel, "
        f"created_at) values ('{person}', '{kind}', '{actor}', '{actor_kind}', "
        f"{q(payload or {})}, {fx._lit(channel)}, '{_iso(at)}') returning id").splitlines()[0])


def inbound(pg: PgCluster, person: str, at: datetime) -> None:
    """An inbound e-mail of the person (the archive-less channel)."""
    event(pg, person, "contact_inbound", "mail-in", at, actor_kind="system", channel="email",
          payload={"ref_sha256": uuid.uuid4().hex * 2})


def send(pg: PgCluster, person: str, actor: str, at: datetime, *, state: str = "sent",
         actor_kind: str = "agent") -> None:
    """One reservation of ``actor`` and its result (permit + journal), at ``at``."""
    ev = event(pg, person, "contact_reserved", actor, at - timedelta(seconds=5),
               actor_kind=actor_kind, channel="email")
    sent = _iso(at) if state in ("sent", "confirmed") else None
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at, sent_at, "
           f"finished_at) values ('{person}', '{actor}', 'reply', 'reply', 'email', "
           f"'{_sha(str(uuid.uuid4()))}', '{state}', {ev}, '{_iso(at - timedelta(seconds=5))}', "
           f"'{_iso(at + timedelta(minutes=10))}', {fx._lit(sent)}, '{_iso(at)}')")
    kind = "contact_sent" if state in ("sent", "confirmed") else "contact_failed"
    event(pg, person, kind, actor, at, actor_kind=actor_kind, channel="email")


def payment(pg: PgCluster, person: str, at: datetime) -> None:
    pg.sql("begin; select set_config('crm_crm.payment_write', '1', true); "
           "insert into crm_events (person_id, kind, actor, actor_kind, payload, "
           f"source_key, created_at) values ('{person}', 'payment_received', "
           f"'payments-observer', 'system', '{{}}', 'pay:{uuid.uuid4()}', '{_iso(at)}'); "
           "commit;")


def refusal(pg: PgCluster, key: str, code: str, status: int, at: datetime) -> None:
    pg.sql("insert into crm_audit (at, key_name, method, route, status, error_code) values "
           f"('{_iso(at)}', '{key}', 'POST', '/crm/v1/persons/{{person_id}}/contact-events', "
           f"{status}, '{code}')")


def metrics(pg: PgCluster, frm: datetime = T0, to: datetime = T0 + timedelta(days=1), *,
            agent: str | None = None, group: str | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    now = now or to
    return js(pg, f"select crm_agent_metrics('{_iso(frm)}', '{_iso(to)}', "
                  f"{fx._lit(agent)}, {fx._lit(group)}, '{_iso(now)}')::text")


def _owner_typed(pg: PgCluster) -> None:
    """The owner marked every archived founder-account message «mine» (an
    unlogged row of origin owner): the tests of the turn order measure the
    founder's baseline row. A permit's own message stays the permit's."""
    pg.sql("insert into crm_unlogged (person_id, chat_tg_id, msg_id, sent_at, origin) "
           "select crm_person_of_chat(d.chat_tg_id), d.chat_tg_id, d.msg_id, d.sent_at, "
           "'owner' from crm_dm_messages d where d.author = 'founder' "
           "and crm_person_of_chat(d.chat_tg_id) is not null "
           "on conflict (chat_tg_id, msg_id) do update set origin = 'owner'")


def row(m: dict[str, Any], agent: str, skill: str | None = None) -> dict[str, Any]:
    found = [r for r in m["rows"] if r["agent"] == agent
             and (skill is None or r.get("skill_version") == skill)]
    assert len(found) == 1, (agent, skill, m["rows"])
    return found[0]


# ── A. registry: migration, table, keys ─────────────────────────────────────


def test_agent_row_checks(pg: PgCluster, ids: dict[str, str]) -> None:
    out = create(pg, "seller")
    assert out["http"] == 201
    body = out["body"]
    assert body["name"] == "seller" and body["status"] == "active"
    assert body["owner"] == "alpha" and body["host"] == "app-host"
    assert body["created_at"]
    assert create(pg, "seller")["error"] == "AGENT_EXISTS"
    # "founder" is the baseline row of the metrics: never an agent's name.
    for bad in ("Seller", "-x", "a" * 41, "имя", "founder"):
        assert create(pg, bad)["error"] == "VALIDATION_ERROR", bad
    assert create(pg, "long", purpose="x" * 201)["error"] == "VALIDATION_ERROR"
    assert create(pg, "st", status="sleeping")["error"] == "VALIDATION_ERROR"
    res = pg.sql("insert into crm_agents (name, status) values ('raw', 'gone')", check=False)
    assert res.returncode != 0


def test_issue_links_key_logs_prefix_only(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    out = issue(pg, "seller", "k1", ["crm:read"], note="первый", key_name="seller-main")
    assert out["http"] == 201
    body = out["body"]
    assert body["key_name"] == "seller-main" and body["sha256_prefix"] == _sha("k1")[:8]
    assert body["scopes"] == ["crm:read"] and body["issued_at"]
    assert pg.value("select a.name from crm_api_keys k join crm_agents a "
                    "on a.id = k.agent_id where k.name = 'seller-main'") == "seller"
    # Default name: the agent's name, then -2, -3 (and never an env key's name).
    assert issue(pg, "seller", "k2", reserved_names=["seller"])["body"]["key_name"] == "seller-2"
    assert issue(pg, "seller", "k3")["body"]["key_name"] == "seller"
    assert issue(pg, "seller", "k4", key_name="seller")["error"] == "KEY_NAME_TAKEN"
    assert issue(pg, "nobody", "k5")["error"] == "AGENT_NOT_FOUND"
    log = js(pg, "select coalesce(json_agg(l order by l.id), '[]')::text from crm_agent_log l")
    issued = [x for x in log if x["kind"] == "key_issued"]
    assert [x["key_name"] for x in issued] == ["seller-main", "seller-2", "seller"]
    assert issued[0]["key_sha8"] == _sha("k1")[:8]
    assert issued[0]["actor"] == "founder-key" and issued[0]["actor_sha8"] == "abcdef01"
    assert not re.search(_HEX64, json.dumps(log)), "a full sha256 in the agent journal"
    # One SQL read gives every key of the agent with its dates.
    keys = js(pg, "select json_agg(json_build_object('name', k.name, 'scopes', k.scopes, "
                  "'issued_at', k.created_at, 'revoked_at', k.revoked_at, 'expires_at', "
                  "k.expires_at)) from crm_api_keys k join crm_agents a on "
                  "a.id = k.agent_id where a.name = 'seller'")
    assert len(keys) == 3 and all("issued_at" in k and "revoked_at" in k for k in keys)


@pytest.mark.parametrize("scopes", [[], ["crm:read", "crm:root"], ["crm:pii"]])
def test_issue_refuses_empty_or_unknown_scopes(pg: PgCluster, ids: dict[str, str],
                                               scopes: list[str]) -> None:
    create(pg, "seller")
    out = issue(pg, "seller", "k1", scopes)
    assert out["error"] == "SCOPES_INVALID" and out["http"] == 422
    assert pg.value("select count(*) from crm_api_keys") == "0"


def test_revoke_sets_revoked_at_and_lookup_refuses(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    name = issue(pg, "seller", "k1")["body"]["key_name"]
    out = js(pg, f"select crm_agent_revoke_key('seller', '{name}', '{{}}', {q(CTX)})::text")
    assert out["http"] == 200 and out["body"]["revoked_at"] and out["body"]["changed"] is True
    again = js(pg, f"select crm_agent_revoke_key('seller', '{name}', '{{}}', {q(CTX)})::text")
    assert again["body"]["changed"] is False
    assert js(pg, f"select crm_key_lookup('{_sha('k1')}')::text")["key"]["revoked"] is True
    assert js(pg, "select crm_agent_revoke_key('seller', 'nope', '{}', "
                  f"{q(CTX)})::text")["error"] == "KEY_NOT_FOUND"
    kinds = pg.value("select string_agg(kind, ',' order by id) from crm_agent_log")
    assert kinds == "agent_created,key_issued,key_revoked"


def test_revoke_of_an_env_key_stores_a_revoked_row(pg: PgCluster, ids: dict[str, str]) -> None:
    """An env-only key: a revoked row of its name and digest overrides it."""
    create(pg, "alpha")
    env = {"env": {"sha256": _sha("env-alpha"), "scopes": ["crm:read", "crm:write"]}}
    out = js(pg, f"select crm_agent_revoke_key('alpha', 'alpha', {q(env)}, "
                 f"{q(CTX)})::text")
    assert out["http"] == 200 and out["body"]["source"] == "env"
    look = js(pg, f"select crm_key_lookup('{_sha('env-alpha')}', 'alpha')::text")
    assert look["key"]["revoked"] is True and look["env_name_in_table"] is True


# ── C. attribution: the stamp, rename ───────────────────────────────────────


def test_events_and_audit_are_stamped_with_agent_and_skill(pg: PgCluster,
                                                           ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-k")
    event(pg, ids["anna"], "note_added", "seller-k", T0)
    assign(pg, "seller", [{"name": "sales-dm", "version": "3.1.0"}])
    event(pg, ids["anna"], "note_added", "seller-k", T0)
    refusal(pg, "seller-k", "OUTSIDE_WINDOW", 422, T0)
    got = pg.value("select string_agg(coalesce(a.name, '-') || ':' || "
                   "coalesce(e.skill_version, '-'), ',' order by e.id) from crm_events e "
                   "left join crm_agents a on a.id = e.agent_id")
    assert got == "seller:-,seller:sales-dm@3.1.0"
    assert pg.value("select a.name || ':' || u.skill_version from crm_audit u "
                    "join crm_agents a on a.id = u.agent_id") == "seller:sales-dm@3.1.0"
    # System rows are never stamped; an env key of the agent's name is the agent's.
    event(pg, ids["anna"], "status_changed", "seller", T0, actor_kind="system",
          payload={"from": "declined", "to": "open", "mode": "auto_reopen"})
    event(pg, ids["anna"], "note_added", "seller", T0)
    assert pg.value("select string_agg(coalesce(agent_id::text, 'null'), ',' order by id) "
                    "from crm_events where actor = 'seller'").split(",")[0] == "null"
    assert pg.value("select count(*) from crm_events where actor = 'seller' "
                    "and agent_id is not null") == "1"
    # Every agent / founder event names its key.
    assert pg.value("select count(*) from crm_events where actor_kind in "
                    "('agent', 'founder') and actor is null") == "0"


def test_rename_of_a_key_keeps_the_agent_metrics(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-old")
    inbound(pg, ids["anna"], T0)
    send(pg, ids["anna"], "seller-old", T0 + timedelta(minutes=4))
    before = row(metrics(pg), "seller")
    pg.sql("update crm_api_keys set name = 'seller-new' where name = 'seller-old'")
    after = row(metrics(pg), "seller")
    assert before == after
    assert after["response"]["answered"] == 1 and after["sends"]["sent"] == 1


# ── assignment: skills, rules, tighten-only overrides ───────────────────


def test_assignment_replace_logs_two_entries(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    a1 = assign(pg, "seller", [{"name": "sales-dm", "version": "3.0.0"}])
    assert a1["http"] == 200 and a1["body"]["skill_version"] == "sales-dm@3.0.0"
    a2 = assign(pg, "seller", [{"name": "sales-dm", "version": "3.1.0"},
                               {"name": "followup", "version": "a1b2c3d"}])
    assert a2["body"]["skill_version"] == "followup@a1b2c3d,sales-dm@3.1.0"
    card = js(pg, "select crm_agents_read('seller')::text")
    assert card["agent"]["assignment"]["skills"][0]["version"] == "3.1.0"
    assert card["agent"]["assignment"]["rules"] == [{"ref": "rules/sales.md"}]
    logs = [x for x in card["log"] if x["kind"] == "assignment_set"]
    assert len(logs) == 2
    assert logs[0]["payload"]["skill_version"] == "followup@a1b2c3d,sales-dm@3.1.0"
    assert logs[1]["payload"]["skill_version"] == "sales-dm@3.0.0"
    assert pg.value("select count(*) from crm_agent_assignments where agent_id = "
                    "(select id from crm_agents where name = 'seller') "
                    "and superseded_at is null") == "1"


@pytest.mark.parametrize("overrides,field", [
    ({"window_start": "09:00"}, "window_start"),
    ({"window_end": "19:00"}, "window_end"),
    ({"max_turns_per_silence": 3}, "max_turns_per_silence"),
    ({"key_followups_per_day": 31}, "key_followups_per_day"),
    ({"followup_after_hours": 12}, "followup_after_hours"),
    ({"followup_cooldown_days": 3}, "followup_cooldown_days"),
    ({"reply_within_minutes": 15}, "reply_within_minutes"),
])
def test_override_that_widens_is_refused(pg: PgCluster, ids: dict[str, str],
                                         overrides: dict[str, Any], field: str) -> None:
    create(pg, "seller")
    out = assign(pg, "seller", [{"name": "sales-dm", "version": "3.0.0"}], overrides)
    assert out["error"] == "OVERRIDE_WIDENS" and out["http"] == 422
    assert out["details"]["field"] == field
    assert pg.value("select count(*) from crm_agent_assignments") == "0"


def test_override_that_tightens_is_stored(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    tight = {"window_start": "11:00", "window_end": "17:00", "max_turns_per_silence": 1,
             "key_followups_per_day": 10, "followup_after_hours": 48,
             "followup_cooldown_days": 14, "reply_within_minutes": 5}
    out = assign(pg, "seller", [{"name": "sales-dm", "version": "3.0.0"}], tight)
    assert out["http"] == 200 and out["body"]["overrides"] == tight


# ── D. metrics ──────────────────────────────────────────────────────────────


def test_response_median_and_p90_nearest_rank(pg: PgCluster, ids: dict[str, str]) -> None:
    """3 inbounds answered in 1, 5 and 20 min: median (nearest rank, ceil(0.5*3)=2nd)
    = 5 min, p90 (ceil(0.9*3)=3rd) = 20 min; an unanswered inbound is counted apart."""
    for person, mins in ((ids["anna"], 1), (ids["boris"], 5), (ids["gleb"], 20)):
        inbound(pg, person, T0)
        send(pg, person, "seller", T0 + timedelta(minutes=mins))
    inbound(pg, ids["ira"], T0 + timedelta(hours=1))      # nobody answered Ira
    send(pg, ids["ira"], "seller", T0 - timedelta(hours=2))  # …but seller wrote her before
    r = row(metrics(pg), "seller")["response"]
    assert r["answered"] == 3
    assert r["median_s"] == 300 and r["p90_s"] == 1200
    assert r["unanswered"] == 1


def test_burst_counts_from_the_first_inbound(pg: PgCluster, ids: dict[str, str]) -> None:
    inbound(pg, ids["anna"], T0)
    inbound(pg, ids["anna"], T0 + timedelta(minutes=3))
    send(pg, ids["anna"], "seller", T0 + timedelta(minutes=7))
    r = row(metrics(pg), "seller")["response"]
    assert r["answered"] == 1 and r["median_s"] == 420


def test_sla_share_boundary_is_ten_minutes_inclusive(pg: PgCluster,
                                                     ids: dict[str, str]) -> None:
    inbound(pg, ids["anna"], T0)
    send(pg, ids["anna"], "seller", T0 + timedelta(minutes=10))
    inbound(pg, ids["boris"], T0)
    send(pg, ids["boris"], "seller", T0 + timedelta(minutes=10, seconds=1))
    sla = row(metrics(pg), "seller")["response"]["within_sla"]
    assert sla == {"n": 1, "of": 2, "share": 0.5, "low_data": True}


def test_status_moves_by_direction(pg: PgCluster, ids: dict[str, str]) -> None:
    def moved(frm: str, to: str, kind: str = "agent", mode: str = "api") -> None:
        event(pg, ids["anna"], "status_changed", "seller" if kind == "agent" else "sys",
              T0 + timedelta(minutes=1), actor_kind=kind,
              payload={"from": frm, "to": to, "mode": mode})
    moved("declined", "open")          # forward: back into work
    moved("postponed", "open")         # forward
    moved("no_response", "postponed")  # forward
    moved("open", "postponed")         # back
    moved("open", "declined")          # close
    moved("postponed", "no_response")  # close
    moved("declined", "open", "system", "auto_reopen")   # auto-reopen (excluded, system)
    m = metrics(pg)
    assert row(m, "seller")["statuses"] == {"total": 6, "forward": 3, "back": 1, "close": 2,
                                            "auto_reopen": 0}
    assert m["auto_reopen"] == 1
    assert m["excluded"]["system"] >= 1


def test_payment_step_is_null_without_the_payment_journal(pg: PgCluster,
                                                          ids: dict[str, str]) -> None:
    send(pg, ids["anna"], "seller", T0)
    f = row(metrics(pg), "seller")["funnel"]
    assert f["payment"] is None
    assert f["touched"] == 1 and f["form"]["of"] == 1


def test_funnel_steps_form_and_dialog(pg: PgCluster, ids: dict[str, str]) -> None:
    send(pg, ids["anna"], "seller", T0)                  # Anna has an application
    send(pg, ids["vera"], "seller", T0)                  # Vera: a registration only
    inbound(pg, ids["anna"], T0 + timedelta(hours=3))    # Anna answered: a dialog
    f = row(metrics(pg), "seller")["funnel"]
    assert f["form"]["n"] == 1 and f["form"]["of"] == 2
    assert f["dialog"]["n"] == 1


def test_debts_promises_and_unanswered(pg: PgCluster, ids: dict[str, str]) -> None:
    def promise(due: str, state: str = "open") -> None:
        ev = event(pg, ids["anna"], "promise_added", "seller", T0)
        resolved = "now()" if state != "open" else "null"
        pg.sql("insert into crm_promises (person_id, kind, due_date, source, state, "
               f"set_by, event_id, resolved_at) values ('{ids['anna']}', 'pay', '{due}', "
               f"'agent', '{state}', 'seller', {ev}, {resolved})")
    promise("2026-11-09")                     # overdue on 10.11
    promise("2026-11-12")                     # open, not due
    promise("2026-11-01", "kept")             # resolved: not a debt
    send(pg, ids["boris"], "seller", T0 - timedelta(hours=1))
    inbound(pg, ids["boris"], T0)             # unanswered 30 min on the clock below
    inbound(pg, ids["gleb"], T0 + timedelta(minutes=25))   # 5 min old: not yet a debt
    send(pg, ids["gleb"], "seller", T0 - timedelta(hours=1))
    d = row(metrics(pg, now=T0 + timedelta(minutes=30)), "seller")["debts"]
    assert d == {"promises_open": 2, "promises_overdue": 1, "unanswered_over_10m": 1}


def test_sends_failed_and_replies_after_send(pg: PgCluster, ids: dict[str, str]) -> None:
    send(pg, ids["anna"], "seller", T0)
    send(pg, ids["boris"], "seller", T0)
    send(pg, ids["gleb"], "seller", T0)
    send(pg, ids["ira"], "seller", T0, state="failed")
    inbound(pg, ids["anna"], T0 + timedelta(hours=5))       # replied within 48 h
    inbound(pg, ids["boris"], T0 + timedelta(hours=49))     # too late
    m = metrics(pg, T0, T0 + timedelta(days=1), now=T0 + timedelta(days=3))
    r = row(m, "seller")
    assert r["sends"] == {"sent": 3, "failed": 1}
    assert r["replies_after_send"] == {"n": 1, "of": 3, "people": 1, "share": 0.3333,
                                       "low_data": True}
    assert m["reply_window_hours"] == 48


def test_antispam_refusals_by_rule(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller")
    refusal(pg, "seller", "OUTSIDE_WINDOW", 422, T0)
    refusal(pg, "seller", "OUTSIDE_WINDOW", 422, T0)
    refusal(pg, "seller", "FOLLOWUP_LIMIT", 409, T0)
    refusal(pg, "seller", "DAILY_CAP", 429, T0)
    refusal(pg, "seller", "CONTACT_BLOCKED", 403, T0)
    refusal(pg, "seller", "VALIDATION_ERROR", 400, T0)      # not an anti-spam refusal
    a = row(metrics(pg), "seller")["antispam"]
    assert a["total"] == 5
    assert a["by_rule"] == {"window": 2, "one_followup": 1, "limit": 1, "dnc": 1}
    assert a["by_code"]["OUTSIDE_WINDOW"] == 2


def test_group_by_skill_version(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller")
    send(pg, ids["vera"], "seller", T0 - timedelta(minutes=1))    # before any assignment
    assign(pg, "seller", [{"name": "sales-dm", "version": "3.0.0"}])
    inbound(pg, ids["anna"], T0)
    send(pg, ids["anna"], "seller", T0 + timedelta(minutes=2))
    assign(pg, "seller", [{"name": "sales-dm", "version": "3.1.0"}])
    inbound(pg, ids["boris"], T0)
    send(pg, ids["boris"], "seller", T0 + timedelta(minutes=8))
    refusal(pg, "seller", "OUTSIDE_WINDOW", 422, T0)
    m = metrics(pg, T0 - timedelta(hours=1), group="skill_version")
    assert m["group_by"] == "skill_version"
    v1 = row(m, "seller", "sales-dm@3.0.0")
    v2 = row(m, "seller", "sales-dm@3.1.0")
    unknown = row(m, "seller", "unknown")
    assert v1["response"]["median_s"] == 120 and v2["response"]["median_s"] == 480
    assert v2["antispam"]["total"] == 1 and v1["antispam"]["total"] == 0
    assert unknown["sends"]["sent"] == 1
    # A registered agent without a row of its own: zeros, version «unknown».
    create(pg, "idle")
    assert row(m, "seller", "sales-dm@3.1.0") and row(
        metrics(pg, T0 - timedelta(hours=1), group="skill_version"), "idle", "unknown")
    flat = metrics(pg, T0 - timedelta(hours=1))
    assert row(flat, "seller")["sends"]["sent"] == 3 and "skill_version" not in row(flat, "seller")


def test_agent_dm_send_without_msg_ids_is_not_a_founder_turn(pg: PgCluster,
                                                              ids: dict[str, str]) -> None:
    """A founder_dm permit finished «sent» without msg_ids: its archived message
    (reconcile could not match it) is the agent's turn, not a hand reply."""
    pg.sql(fx.dm_sql(fx.TG_ANNA, 20, "lead", "Сколько стоит?", _iso(T0)))
    ev = event(pg, ids["anna"], "contact_reserved", "seller", T0 + timedelta(minutes=3))
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at, sent_at, "
           f"finished_at) values ('{ids['anna']}', 'seller', 'reply', 'reply', 'founder_dm', "
           f"'{_sha('x')}', 'sent', {ev}, '{_iso(T0 + timedelta(minutes=3))}', "
           f"'{_iso(T0 + timedelta(minutes=13))}', '{_iso(T0 + timedelta(minutes=3))}', "
           f"'{_iso(T0 + timedelta(minutes=4))}')")
    pg.sql(fx.dm_sql(fx.TG_ANNA, 21, "founder", "Цена на сайте",
                     _iso(T0 + timedelta(minutes=3, seconds=20))))
    # Even marked «mine», a message the permit claims stays the agent's.
    _owner_typed(pg)
    m = metrics(pg)
    founder = [r for r in m["rows"] if r["baseline"]][0]
    assert founder["sends"]["sent"] == 0 and founder["response"]["answered"] == 0
    seller = row(m, "seller")
    assert seller["sends"]["sent"] == 1 and seller["response"]["median_s"] == 180
    # A hand reply in the chat later on (marked «mine») is the founder's.
    pg.sql(fx.dm_sql(fx.TG_ANNA, 22, "lead", "Спасибо", _iso(T0 + timedelta(hours=2)))
           + fx.dm_sql(fx.TG_ANNA, 23, "founder", "Пожалуйста",
                       _iso(T0 + timedelta(hours=2, minutes=1))))
    _owner_typed(pg)
    founder = [r for r in metrics(pg)["rows"] if r["baseline"]][0]
    assert founder["sends"]["sent"] == 1 and founder["response"]["median_s"] == 60


def test_founder_baseline_row(pg: PgCluster, ids: dict[str, str]) -> None:
    inbound(pg, ids["anna"], T0)
    send(pg, ids["anna"], "owner-screen", T0 + timedelta(minutes=6), actor_kind="founder")
    # Boris writes in the DM; the founder answers by hand (no permit claims it)
    # and marks the message «mine» (unmarked it is nobody's – «unknown»).
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Здравствуйте", _iso(T0))
           + fx.dm_sql(fx.TG_BORIS, 11, "founder", "Добрый день", _iso(T0 + timedelta(minutes=2))))
    pg.sql("insert into crm_unlogged (person_id, chat_tg_id, msg_id, sent_at, origin) "
           f"values ('{ids['boris']}', {fx.TG_BORIS}, 11, '{_iso(T0 + timedelta(minutes=2))}', "
           "'owner')")
    inbound(pg, ids["gleb"], T0)
    send(pg, ids["gleb"], "seller", T0 + timedelta(minutes=1))
    m = metrics(pg, agent="seller")
    founder = [r for r in m["rows"] if r["baseline"]]
    assert len(founder) == 1 and founder[0]["agent"] == "founder"
    assert founder[0]["actor_kind"] == "founder"
    assert founder[0]["response"]["answered"] == 2
    # [120 s (the archive), 360 s]: nearest rank ceil(0.5*2) = 1st.
    assert founder[0]["response"]["median_s"] == 120
    assert {r["agent"] for r in m["rows"]} == {"seller", "founder"}


def test_excluded_rows_are_counted(pg: PgCluster, ids: dict[str, str]) -> None:
    event(pg, ids["anna"], "backfilled", "backfill", T0, actor_kind="system")
    event(pg, ids["anna"], "status_changed", "ai-watcher", T0, actor_kind="ai",
          payload={"from": "open", "to": "declined", "mode": "ai"})
    event(pg, ids["anna"], "status_changed", "inbound", T0, actor_kind="system",
          payload={"from": "declined", "to": "open", "mode": "auto_reopen"})
    event(pg, ids["anna"], "note_added", "seller", T0)
    inbound(pg, ids["anna"], T0)          # an input of the metrics, not an exclusion
    ex = metrics(pg)["excluded"]
    assert ex == {"backfilled": 1, "system": 1, "ai": 1}


def test_first_write_creates_the_agent_row(pg: PgCluster, ids: dict[str, str]) -> None:
    """No registry row, no setup: a key's first touch is a metrics row."""
    assert [r for r in metrics(pg)["rows"] if not r["baseline"]] == []
    send(pg, ids["anna"], "fresh-key", T0)
    r = row(metrics(pg), "fresh-key")
    assert r["registered"] is False and r["sends"]["sent"] == 1


def test_period_is_bounded(pg: PgCluster, ids: dict[str, str]) -> None:
    res = pg.sql(f"select crm_agent_metrics('{_iso(T0)}', "
                 f"'{_iso(T0 + timedelta(days=91))}', null, null, null)", check=False)
    assert res.returncode != 0 and "period" in res.stderr


def test_metrics_for_all_agents_over_30_days_is_fast(pg: PgCluster, ids: dict[str, str]) -> None:
    """>= 10 000 journal rows, every agent, 30 days (local cluster)."""
    people = list(ids.values())
    agents = [f"agent-{i}" for i in range(8)]
    start = T0 - timedelta(days=30)
    names = ",".join(f"'{a}'" for a in agents)
    pg.sql(f"""
      insert into crm_events (person_id, kind, actor, actor_kind, payload, channel, created_at)
      select (array[{','.join(f"'{p}'::uuid" for p in people)}])[1 + g % {len(people)}],
             case g % 4 when 0 then 'contact_inbound' when 1 then 'contact_sent'
                        when 2 then 'status_changed' else 'note_added' end,
             case g % 4 when 0 then 'mail-in'
                        else (array[{names}])[1 + (g / 4) % {len(agents)}] end,
             case g % 4 when 0 then 'system' else 'agent' end,
             case g % 4 when 2 then '{{"from": "open", "to": "declined"}}'::jsonb
                        else '{{}}'::jsonb end,
             'email', '{_iso(start)}'::timestamptz + make_interval(mins => g * 4)
        from generate_series(1, 10800) g;
      insert into crm_contact_permits (person_id, key_name, purpose, rule, channel,
             state, reserved_event_id, created_at, expires_at, sent_at, finished_at)
      select e.person_id, e.actor, 'reply', 'reply', 'email', 'sent', null, e.created_at,
             e.created_at + interval '10 minutes', e.created_at, e.created_at
        from crm_events e where e.kind = 'contact_sent';
      -- The DM archive of the same month: 6 000 messages in the cast's 4 chats.
      insert into crm_dm_messages (chat_tg_id, msg_id, author, text, sent_at)
      select (array[{fx.TG_ANNA}, {fx.TG_BORIS}, {fx.TG_GLEB}, {fx.TG_IRA}])[1 + g % 4],
             1000 + g, case when g % 3 = 0 then 'founder' else 'lead' end, 'текст',
             '{_iso(start)}'::timestamptz + make_interval(mins => g * 7)
        from generate_series(1, 6000) g;
    """)
    assert int(pg.value("select count(*) from crm_events")) >= 10000
    t = time.monotonic()
    m = metrics(pg, start, T0)
    took = time.monotonic() - t
    events = pg.value("select count(*) from crm_events")
    print(f"\nperf: crm_agent_metrics 30 days, {events} events, {len(m['rows'])} rows: "
          f"{took:.3f} s")
    # The agents' rows (+ the founder's baseline and the «unknown» row of
    # the founder-account messages nobody marked).
    assert len([r for r in m["rows"] if r["actor_kind"] == "agent"]) == len(agents)
    assert {r["actor_kind"] for r in m["rows"]} == {"agent", "founder", "unknown"}
    assert took <= 2.0


# ── ─────────────


def _baseline(m: dict[str, Any]) -> dict[str, Any]:
    return [r for r in m["rows"] if r["baseline"]][0]


def test_same_second_lead_then_founder_is_an_answer(pg: PgCluster, ids: dict[str, str]) -> None:
    """Telegram dates are whole seconds – a lead message and the founder's
    answer of the same second keep their msg_id order in the chat (answered),
    a founder message before the lead's one in that second answers nothing."""
    at = _iso(T0)
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Сколько стоит?", at)
           + fx.dm_sql(fx.TG_BORIS, 11, "founder", "Цена на сайте", at)
           + fx.dm_sql(fx.TG_GLEB, 10, "founder", "Добрый день", at)
           + fx.dm_sql(fx.TG_GLEB, 11, "lead", "А рассрочка?", at))
    _owner_typed(pg)
    founder = _baseline(metrics(pg, now=T0 + timedelta(hours=1)))
    assert founder["response"]["answered"] == 1          # Boris: 10 → 11
    assert founder["response"]["median_s"] == 0
    assert founder["response"]["unanswered"] == 1        # Gleb: 11 after our 10
    assert founder["debts"]["unanswered_over_10m"] == 1
    assert founder["sends"]["sent"] == 2


def test_same_second_in_two_chats_stays_unanswered(pg: PgCluster, ids: dict[str, str]) -> None:
    """Two chats of one person in one second are unordered: the person's message
    is never answered by the other chat's (fail-safe toward a debt, as /debts)."""
    pg.sql(f"insert into crm_person_owners (kind, value, person_id, basis) values "
           f"('tg_id', '202', '{ids['anna']}', 'manual')")
    at = _iso(T0)
    pg.sql(fx.dm_sql(202, 5, "lead", "Вопрос", at)
           + fx.dm_sql(fx.TG_ANNA, 40, "founder", "Ответ в другой чат", at))
    _owner_typed(pg)
    founder = _baseline(metrics(pg, now=T0 + timedelta(hours=1)))
    assert founder["response"]["answered"] == 0
    assert founder["response"]["unanswered"] == 1


def test_permit_without_msg_ids_claims_only_its_own_chat(pg: PgCluster,
                                                          ids: dict[str, str]) -> None:
    """A founder_dm permit sent without msg_ids in chat 101 never claims
    the founder's hand message in the person's other chat 202."""
    pg.sql(f"insert into crm_person_owners (kind, value, person_id, basis) values "
           f"('tg_id', '101', '{ids['anna']}', 'manual'), "
           f"('tg_id', '202', '{ids['anna']}', 'manual')")
    pg.sql(fx.dm_sql(202, 5, "lead", "Здравствуйте", _iso(T0)))
    ev = event(pg, ids["anna"], "contact_reserved", "seller", T0 + timedelta(minutes=1))
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at, sent_at, "
           f"finished_at, chat_tg_id) values ('{ids['anna']}', 'seller', 'reply', 'reply', "
           f"'founder_dm', '{_sha('y')}', 'sent', {ev}, '{_iso(T0 + timedelta(minutes=1))}', "
           f"'{_iso(T0 + timedelta(minutes=11))}', '{_iso(T0 + timedelta(minutes=1))}', "
           f"'{_iso(T0 + timedelta(minutes=1))}', 101)")
    # The permit's own message in 101 is not archived (yet); the founder's hand
    # message in 202 falls within the reservation window.
    pg.sql(fx.dm_sql(202, 6, "founder", "Вручную", _iso(T0 + timedelta(minutes=2))))
    _owner_typed(pg)
    m = metrics(pg, now=T0 + timedelta(hours=1))
    assert _baseline(m)["sends"]["sent"] == 1
    assert row(m, "seller")["sends"]["sent"] == 1


def test_acked_inbound_is_no_unanswered_debt(pg: PgCluster, ids: dict[str, str]) -> None:
    """An inbound the watcher bound «needs no reply» to («спасибо») is
    neither unanswered nor a debt (crm_agent_bound_verdict, the /debts rule)."""
    send(pg, ids["anna"], "seller", T0 - timedelta(hours=1))
    send(pg, ids["boris"], "seller", T0 - timedelta(hours=1))
    pg.sql(fx.dm_sql(fx.TG_ANNA, 20, "lead", "Спасибо", _iso(T0))
           + fx.dm_sql(fx.TG_BORIS, 20, "lead", "А когда старт?", _iso(T0)))
    # The watcher's verdict on the application, bound to message 20 (/debts).
    pg.sql("update crm_applications set ai_needs_reply = false, "
           f"ai_needs_reply_inbound_msg_id = 20 where id = '{fx.APP_ANNA}'")
    r = row(metrics(pg, now=T0 + timedelta(minutes=30)), "seller")
    assert r["response"]["unanswered"] == 1
    assert r["debts"]["unanswered_over_10m"] == 1
    # A newer question after the «спасибо» is owed again.
    pg.sql(fx.dm_sql(fx.TG_ANNA, 21, "lead", "А скидка будет?", _iso(T0 + timedelta(minutes=1))))
    r = row(metrics(pg, now=T0 + timedelta(minutes=30)), "seller")
    assert r["debts"]["unanswered_over_10m"] == 2


def test_stamp_clears_a_caller_stamp_on_system_rows(pg: PgCluster, ids: dict[str, str]) -> None:
    """A system / AI row never keeps a caller-supplied agent_id / skill_version."""
    create(pg, "seller")
    agent_id = pg.value("select id from crm_agents where name = 'seller'")
    eid = pg.value(
        "insert into crm_events (person_id, kind, actor, actor_kind, payload, agent_id, "
        f"skill_version) values ('{ids['anna']}', 'note_added', 'ai-watcher', 'ai', '{{}}', "
        f"{agent_id}, 'evil@1') returning id").splitlines()[0]
    assert pg.value(f"select coalesce(agent_id::text, 'null') || '|' || "
                    f"coalesce(skill_version, 'null') from crm_events where id = {eid}") \
        == "null|null"


def test_issue_refuses_the_founder_scope(pg: PgCluster, ids: dict[str, str]) -> None:
    """crm:founder is never issued through the registry (a stolen founder key
    must not mint a lasting one); agent:* scopes stay allowed."""
    create(pg, "seller")
    out = issue(pg, "seller", "k1", ["crm:read", "crm:founder"])
    assert out["error"] == "SCOPE_NOT_ISSUABLE" and out["http"] == 422
    assert out["details"] == {"scopes": ["crm:founder"]}
    assert issue(pg, "seller", "k2", ["agent:notes:write", "crm:read"])["http"] == 201
    assert pg.value("select count(*) from crm_api_keys where 'crm:founder' = any (scopes) "
                    "and agent_id is not null") == "0"


def test_retire_revokes_the_agent_keys_pause_does_not(pg: PgCluster,
                                                      ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller")
    issue(pg, "seller", "k2", key_name="seller-2")

    def update(status: str) -> dict[str, Any]:
        return js(pg, f"select crm_agent_update('seller', {q({'status': status})}, "
                      f"{q(CTX)})::text")

    assert update("paused")["http"] == 200
    assert pg.value("select count(*) from crm_api_keys where revoked_at is null "
                    "and name like 'seller%'") == "2"
    out = update("retired")
    assert out["http"] == 200 and out["body"]["keys_revoked"] == ["seller", "seller-2"]
    assert pg.value("select count(*) from crm_api_keys where revoked_at is null "
                    "and name like 'seller%'") == "0"
    log = js(pg, "select json_agg(json_build_object('kind', kind, 'key', key_name, "
                 "'payload', payload) order by id)::text from crm_agent_log")
    revoked = [x for x in log if x["kind"] == "key_revoked"]
    assert [x["key"] for x in revoked] == ["seller", "seller-2"]
    assert all(x["payload"] == {"source": "table", "reason": "agent_retired"} for x in revoked)
    lookup = js(pg, f"select crm_key_lookup('{_sha('k1')}', null)::text")
    assert lookup["key"]["revoked"] is True


def test_assignment_skill_version_over_200_is_a_validation_error(pg: PgCluster,
                                                                 ids: dict[str, str]) -> None:
    """Two valid skills can join into a skill_version longer than the column's
    200: a 422, never a check violation (503)."""
    create(pg, "seller")
    v40 = "1" + "0" * 39
    first = {"name": "a" * 64, "version": v40}                  # 105 chars
    ok = {"name": "b" * 53, "version": v40}                     # 94: 105 + 1 + 94 = 200
    out = assign(pg, "seller", [first, ok])
    assert out["http"] == 200 and len(out["body"]["skill_version"]) == 200
    long = {"name": "b" * 54, "version": v40}                   # 201
    out = assign(pg, "seller", [first, long])
    assert out["http"] == 422 and out["error"] == "VALIDATION_ERROR"
    assert out["details"] == {"field": "skills", "max_length": 200}


def test_empty_data_gives_null_median_p90_and_share(pg: PgCluster, ids: dict[str, str]) -> None:
    """No data: median_s / p90_s / share are null (never 0), counts 0."""
    create(pg, "idle")
    m = metrics(pg)
    for r in (row(m, "idle"), _baseline(m)):
        assert r["response"]["answered"] == 0
        assert r["response"]["median_s"] is None and r["response"]["p90_s"] is None
        assert r["response"]["within_sla"] == {"n": 0, "of": 0, "share": None, "low_data": True}
        assert r["replies_after_send"]["share"] is None
        assert r["funnel"]["form"]["share"] is None and r["funnel"]["dialog"]["share"] is None
    assert m["unassigned"] == {"unanswered": 0, "unanswered_over_10m": 0}


def _dm_permit(pg: PgCluster, person: str, chat: int, sent: datetime,
               msg_ids: list[int]) -> None:
    """A founder_dm permit of «seller» sent at ``sent`` (server time, with a
    fraction of a second), with / without the msg_ids of its message."""
    ev = event(pg, person, "contact_reserved", "seller", sent - timedelta(seconds=30))
    ids_sql = "array[" + ",".join(map(str, msg_ids)) + "]::bigint[]" if msg_ids \
        else "'{}'::bigint[]"
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at, sent_at, "
           f"finished_at, chat_tg_id, msg_ids) values ('{person}', 'seller', 'reply', 'reply', "
           f"'founder_dm', '{_sha(str(uuid.uuid4()))}', 'sent', {ev}, "
           f"'{_iso(sent - timedelta(seconds=30))}', '{_iso(sent + timedelta(minutes=10))}', "
           f"'{_iso(sent)}', '{_iso(sent)}', {chat}, {ids_sql})")


def test_permit_sent_at_fraction_keeps_the_chat_order(pg: PgCluster, ids: dict[str, str]) -> None:
    """A permit's sent_at is server time (a fraction of a second after the
    Telegram date of its message): the person's message right after ours in the
    same second is unanswered, never «answered in 0 s» by our earlier send."""
    # Boris: our message 101 (12:00:00, archived), then his 102 in the same second.
    pg.sql(fx.dm_sql(fx.TG_BORIS, 101, "founder", "Цена на сайте", _iso(T0))
           + fx.dm_sql(fx.TG_BORIS, 102, "lead", "А рассрочка?", _iso(T0)))
    _dm_permit(pg, ids["boris"], fx.TG_BORIS, T0 + timedelta(milliseconds=700), [101])
    # Gleb: a send without msg_ids at 12:00:01.2, his message dated 12:00:01.
    pg.sql(fx.dm_sql(fx.TG_GLEB, 50, "lead", "Здравствуйте", _iso(T0 + timedelta(seconds=1))))
    _dm_permit(pg, ids["gleb"], fx.TG_GLEB, T0 + timedelta(seconds=1, milliseconds=200), [])
    m = metrics(pg, now=T0 + timedelta(hours=1))
    seller = row(m, "seller")
    assert seller["sends"]["sent"] == 2
    assert seller["response"]["answered"] == 0
    assert seller["response"]["unanswered"] == 2
    assert _baseline(m)["sends"]["sent"] == 0       # both archived sends are claimed


# ── ──────────────────────


def _legacy_key(pg: PgCluster, name: str, secret: str, agent: str | None = None) -> None:
    """A key row stored by hand (before the registry): no agent link, or
    linked to ``agent`` explicitly."""
    link = f"(select id from crm_agents where name = '{agent}')" if agent else "null"
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes, agent_id) values "
           f"('{name}', '{_sha(secret)}', '{{crm:read}}', {link})")


def _update(pg: PgCluster, agent: str, req: dict[str, Any]) -> dict[str, Any]:
    return js(pg, f"select crm_agent_update('{agent}', {q(req)}, {q(CTX)})::text")


def _active(pg: PgCluster, *names: str) -> list[str]:
    listed = ",".join(f"'{n}'" for n in names)
    return pg.value("select coalesce(string_agg(name, ',' order by name), '') from "
                    f"crm_api_keys where revoked_at is null and name in ({listed})"
                    ).split(",") if names else []


def _revoked_log(pg: PgCluster) -> list[dict[str, Any]]:
    return js(pg, "select coalesce(json_agg(json_build_object('agent', a.name, 'key', l.key_name, "
                  "'sha8', l.key_sha8, 'actor', l.actor, 'actor_sha8', l.actor_sha8, "
                  "'payload', l.payload) order by l.id), '[]')::text from crm_agent_log l "
                  "join crm_agents a on a.id = l.agent_id where l.kind = 'key_revoked'")


def test_owns_key_predicate(pg: PgCluster, ids: dict[str, str]) -> None:
    """A key is the agent's when linked to it, or unlinked AND of its name;
    an explicit link elsewhere wins over the name. Never null."""
    cases = {"1, 'x', 1, 'seller'": "t", "null, 'seller', 1, 'seller'": "t",
             "2, 'seller', 1, 'seller'": "f", "null, 'other', 1, 'seller'": "f",
             "null, null, 1, 'seller'": "f"}
    for args, want in cases.items():
        assert pg.value(f"select crm_agent_owns_key({args})") == want, args
    assert pg.value("select provolatile from pg_proc where proname = 'crm_agent_owns_key'") \
        == "i"


def test_retire_revokes_legacy_and_expired_keys_only_of_the_agent(pg: PgCluster,
                                                                  ids: dict[str, str]) -> None:
    """Retirement revokes every key the agent owns – linked, unlinked of its
    name (stored before), expired but unrevoked – and nothing else: an
    unrelated key and a key of another agent named like this one stay."""
    create(pg, "seller")
    create(pg, "buyer")
    issue(pg, "seller", "k-linked", key_name="seller-2")
    # Issuance refuses a past expiry, so ask for one an hour ahead of the DATABASE clock
    # (never a fixed date: it rots), then expire the key by hand.
    soon = pg.value("select to_char((now() + interval '1 hour') at time zone 'utc', "
                    "'YYYY-MM-DD\"T\"HH24:MI:SS\"+00:00\"')")
    issued = issue(pg, "seller", "k-exp", key_name="seller-exp", expires_at=soon)
    assert issued["http"] == 201, issued
    pg.sql("update crm_api_keys set expires_at = now() - interval '1 day' "
           "where name = 'seller-exp'")
    _legacy_key(pg, "seller", "k-legacy")                       # unlinked, its name
    _legacy_key(pg, "unrelated", "k-unrelated")
    _legacy_key(pg, "buyer-x", "k-buyer")
    # A key named like buyer but explicitly linked to seller: seller's, not buyer's.
    _legacy_key(pg, "buyer-2", "k-b2", agent="seller")
    out = _update(pg, "seller", {"status": "retired"})
    assert out["http"] == 200
    assert out["body"]["keys_revoked"] == ["buyer-2", "seller", "seller-2", "seller-exp"]
    assert _active(pg, "seller", "seller-2", "seller-exp", "buyer-2", "unrelated", "buyer-x") \
        == ["buyer-x", "unrelated"]
    log = _revoked_log(pg)
    assert [x["key"] for x in log] == ["buyer-2", "seller", "seller-2", "seller-exp"]
    assert all(x["agent"] == "seller" and x["actor"] == "founder-key"
               and x["actor_sha8"] == "abcdef01" and re.fullmatch(r"[0-9a-f]{8}", x["sha8"])
               and x["payload"] == {"source": "table", "reason": "agent_retired"} for x in log)
    assert js(pg, f"select crm_key_lookup('{_sha('k-legacy')}', null)::text")["key"][
        "revoked"] is True
    # The legacy key is now linked to the agent (its history stays attributed).
    assert pg.value("select a.name from crm_api_keys k join crm_agents a "
                    "on a.id = k.agent_id where k.name = 'seller'") == "seller"


def test_retire_of_another_agent_spares_a_same_name_key_linked_elsewhere(
        pg: PgCluster, ids: dict[str, str]) -> None:
    """An explicit link wins over the name – in revoke, retire and the registry."""
    create(pg, "seller")
    create(pg, "buyer")
    _legacy_key(pg, "buyer", "k-b", agent="seller")
    reg = js(pg, "select crm_agents_read('buyer')::text")["agent"]["keys"]
    assert reg == []
    assert [k["name"] for k in js(pg, "select crm_agents_read('seller')::text")["agent"][
        "keys"]] == ["buyer"]
    refused = js(pg, f"select crm_agent_revoke_key('buyer', 'buyer', '{{}}', {q(CTX)})::text")
    assert refused["error"] == "KEY_NOT_FOUND"
    assert _update(pg, "buyer", {"status": "retired"})["body"]["keys_revoked"] == []
    assert _active(pg, "buyer") == ["buyer"]


def test_repeated_retirement_repairs_without_duplicate_journal(pg: PgCluster,
                                                               ids: dict[str, str]) -> None:
    """Retiring a retired agent again revokes a key of it still active (a
    legacy row found later) – one journal row per changed key, none when nothing
    changes."""
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-2")
    assert _update(pg, "seller", {"status": "retired"})["body"]["keys_revoked"] == ["seller-2"]
    _legacy_key(pg, "seller", "k-late")
    again = _update(pg, "seller", {"status": "retired"})
    assert again["http"] == 200 and again["body"]["keys_revoked"] == ["seller"]
    assert again["body"]["changed"] == []
    third = _update(pg, "seller", {"status": "retired"})
    assert third["body"]["keys_revoked"] == []
    assert [x["key"] for x in _revoked_log(pg)] == ["seller-2", "seller"]
    assert pg.value("select count(*) from crm_agent_log where kind = 'agent_updated'") == "1"


def test_create_as_retired_revokes_the_legacy_keys_of_its_name(pg: PgCluster,
                                                               ids: dict[str, str]) -> None:
    """Registering an agent directly as retired over a legacy key of its
    name revokes that key in the same transaction (journal + keys_revoked)."""
    _legacy_key(pg, "ghost", "k-ghost")
    out = create(pg, "ghost", status="retired")
    assert out["http"] == 201 and out["body"]["keys_revoked"] == ["ghost"]
    assert _active(pg, "ghost") == [""]
    assert [(x["key"], x["payload"]) for x in _revoked_log(pg)] == [
        ("ghost", {"source": "table", "reason": "agent_retired"})]
    active = create(pg, "alive")
    assert active["http"] == 201 and active["body"]["keys_revoked"] == []


def test_retirement_journal_failure_rolls_back_the_revocation(pg: PgCluster,
                                                              ids: dict[str, str]) -> None:
    """Revocation and its journal are one transaction – a journal write that
    fails leaves every key active and the agent not retired."""
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-2")
    _legacy_key(pg, "seller", "k-legacy")
    res = pg.sql("begin; create function pg_temp.fail_rev() returns trigger language plpgsql as "
                 "$f$ begin if new.kind = 'key_revoked' then raise exception 'journal down'; "
                 "end if; return new; end $f$; create trigger fail_rev before insert on "
                 "crm_agent_log for each row execute function pg_temp.fail_rev(); "
                 f"select crm_agent_update('seller', {q({'status': 'retired'})}, "
                 f"{q(CTX)}); commit;", check=False)
    assert res.returncode != 0 and "journal down" in res.stderr
    assert _active(pg, "seller", "seller-2") == ["seller", "seller-2"]
    assert pg.value("select status from crm_agents where name = 'seller'") == "active"
    assert pg.value("select count(*) from pg_trigger where tgname = 'fail_rev'") == "0"


def test_issue_waits_for_a_concurrent_retirement(pg: PgCluster, ids: dict[str, str]) -> None:
    """Issue and retire serialise on the agent row: an issue that starts
    while a retirement is uncommitted waits for it and answers AGENT_RETIRED."""
    import subprocess

    from tests.pgrest_harness import PG_BIN
    create(pg, "seller")
    retire = subprocess.Popen(
        [str(PG_BIN / "psql"), "-h", str(pg.socket_dir), "-U", "postgres", "-d", pg.db,
         "-v", "ON_ERROR_STOP=1", "-At", "-c",
         f"begin; select crm_agent_update('seller', {q({'status': 'retired'})}, "
         f"{q(CTX)}); select pg_sleep(1.5); commit;"],
        env=pg.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while pg.value("select count(*) from pg_stat_activity where query like "
                       "'%pg_sleep(1.5)%' and pid <> pg_backend_pid()") == "0":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        t = time.monotonic()
        out = issue(pg, "seller", "k-race", key_name="seller-race")
        assert time.monotonic() - t >= 0.5                     # it waited for the row lock
        assert out["http"] == 409 and out["error"] == "AGENT_RETIRED"
    finally:
        assert retire.wait(15) == 0, retire.stderr.read() if retire.stderr else ""
    assert pg.value("select count(*) from crm_api_keys where name = 'seller-race'") == "0"


def test_retire_probe_legacy_row_of_the_agent_name(pg: PgCluster, ids: dict[str, str]) -> None:
    """A row «seller» with agent_id null → create seller →
    retired: keys_revoked holds it and the lookup answers revoked."""
    _legacy_key(pg, "seller", "k-probe")
    create(pg, "seller")
    out = _update(pg, "seller", {"status": "retired"})
    assert "seller" in out["body"]["keys_revoked"]
    assert js(pg, f"select crm_key_lookup('{_sha('k-probe')}', null)::text")["key"][
        "revoked"] is True


@pytest.mark.parametrize(("bot_msg", "answered", "median"), [(3, 1, 300), (999, 1, 300)])
def test_bot_permit_msg_ids_never_match_the_founder_archive(pg: PgCluster, ids: dict[str, str],
                                                            bot_msg: int, answered: int,
                                                            median: int) -> None:
    """An crm_bot permit's msg_ids are the bot's ids – never matched
    against the founder DM archive (only founder_dm permits are). The bot
    answers 5 min after the lead; an old founder message 3 of that chat (a day
    before) must not move the turn to its time. Control: msg_ids [999]."""
    pg.sql(fx.dm_sql(fx.TG_BORIS, 3, "founder", "Старое", _iso(T0 - timedelta(days=1)))
           + fx.dm_sql(fx.TG_BORIS, 10, "lead", "Вопрос", _iso(T0)))
    sent = T0 + timedelta(minutes=5)
    ev = event(pg, ids["boris"], "contact_reserved", "seller", sent - timedelta(seconds=30))
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at, sent_at, "
           f"finished_at, chat_tg_id, msg_ids) values ('{ids['boris']}', 'seller', 'reply', "
           f"'reply', 'crm_bot', '{_sha(str(uuid.uuid4()))}', 'sent', {ev}, "
           f"'{_iso(sent - timedelta(seconds=30))}', '{_iso(sent + timedelta(minutes=10))}', "
           f"'{_iso(sent)}', '{_iso(sent)}', {fx.TG_BORIS}, array[{bot_msg}]::bigint[])")
    seller = row(metrics(pg, now=T0 + timedelta(hours=1)), "seller")
    assert seller["sends"]["sent"] == 1
    assert seller["response"]["answered"] == answered
    assert seller["response"]["median_s"] == median


def test_permit_that_saw_the_inbound_of_its_second_answers_it(pg: PgCluster,
                                                              ids: dict[str, str]) -> None:
    """A Telegram permit without an archived message whose reservation saw the
    person's message of the same second (inbound_at) stays at its own time,
    after it (crm_turns): an answer, not a debt."""
    at = T0 + timedelta(seconds=1)
    pg.sql(fx.dm_sql(fx.TG_GLEB, 50, "lead", "Здравствуйте", _iso(at)))
    _dm_permit(pg, ids["gleb"], fx.TG_GLEB, at + timedelta(milliseconds=200), [])
    pg.sql(f"update crm_contact_permits set inbound_at = '{_iso(at)}' "
           f"where chat_tg_id = {fx.TG_GLEB}")
    seller = row(metrics(pg, now=T0 + timedelta(hours=1)), "seller")
    assert seller["response"]["answered"] == 1 and seller["response"]["unanswered"] == 0
    assert seller["debts"]["unanswered_over_10m"] == 0


# ── (acknowledgement as /debts, watcher stamps, _after) ───────

_S = "2026-11-10T09:00:00+00:00"
_OLDER = "2026-11-10T08:59:59+00:00"


def _m(chat: int, msg: int, at: str = _S) -> dict[str, Any]:
    return {"chat_tg_id": chat, "msg_id": msg, "sent_at": at}


def _app(flag: Any, *, tg: int = 1, msg: int | None = None,
         at: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"tg_id": tg, "ai_needs_reply": flag}
    if msg is not None:
        out["ai_needs_reply_inbound_msg_id"] = msg
    if at is not None:
        out["ai_needs_reply_inbound_at"] = at
    return out


_CAP = 20
_VERDICT_CASES: dict[str, tuple[list[dict[str, Any]], str | None, list[dict[str, Any]]]] = {
    "no_inbound": ([_app(False, msg=2)], None, [_m(1, 2)]),
    "same_chat_latest_id": ([_app(False, msg=2)], _S, [_m(1, 2), _m(1, 1)]),
    "two_chats_same_second_ack_newest": ([_app(False, msg=2)], _S, [_m(1, 2), _m(2, 7)]),
    "two_chats_same_second_ack_other": ([_app(False, tg=2, msg=7)], _S, [_m(1, 8), _m(2, 7)]),
    "stale_msg_id": ([_app(False, msg=1)], _S, [_m(1, 2), _m(1, 1)]),
    "time_one_message": ([_app(False, at=_S)], _S, [_m(1, 2), _m(1, 1, _OLDER)]),
    "time_two_messages": ([_app(False, at=_S)], _S, [_m(1, 2), _m(1, 1)]),
    "time_stale": ([_app(False, at=_OLDER)], _S, [_m(1, 2), _m(1, 1, _OLDER)]),
    "true_defeats_false": ([_app(False, msg=2), _app(True, at=_S)], _S, [_m(1, 2)]),
    "only_true": ([_app(True, msg=2)], _S, [_m(1, 2)]),
    "not_a_bool": ([_app(None, msg=2)], _S, [_m(1, 2)]),
    "wrong_chat": ([_app(False, tg=9, msg=2)], _S, [_m(1, 2)]),
    "newer_inbound_stamp": ([_app(False, msg=2)], "2026-11-10T09:00:05+00:00", [_m(1, 2)]),
    "full_capped_tail": ([_app(False, msg=100 + _CAP)], _S,
                         [_m(1, 100 + _CAP - i) for i in range(_CAP)]),
    "capped_tail_reaching_older": ([_app(False, msg=100 + _CAP)], _S,
                                   [_m(1, 100 + _CAP - i) for i in range(_CAP - 1)]
                                   + [_m(2, 5, _OLDER)]),
    "no_apps": ([], _S, [_m(1, 2)]),
    "empty_tail": ([_app(False, msg=2)], _S, []),
}


@pytest.mark.parametrize("case", sorted(_VERDICT_CASES))
def test_bound_verdict_sql_equals_python(pg: PgCluster, ids: dict[str, str], case: str) -> None:
    """crm_agent_bound_verdict is app.crm_api.bound_verdict in SQL –
    the same tri-state on the same facts (differential)."""
    from app import crm_api
    apps, inbound, tail = _VERDICT_CASES[case]
    assert crm_api._SAME_SECOND == _CAP
    want = crm_api.bound_verdict(
        apps, datetime.fromisoformat(inbound) if inbound else None, tail)
    got = pg.value(f"select coalesce(crm_agent_bound_verdict({q(apps)}, "
                   f"{fx._lit(inbound)}::timestamptz, {q(tail)})::text, 'null')")
    assert got == {True: "true", False: "false", None: "null"}[want], (case, want)


def _ack(pg: PgCluster, app: str, *, msg: int | None = None, at: datetime | None = None,
         needs: bool = False) -> None:
    pg.sql(f"update crm_applications set ai_needs_reply = {fx._lit(needs)}, "
           f"ai_needs_reply_inbound_msg_id = {fx._lit(msg)}, "
           f"ai_needs_reply_inbound_at = {fx._lit(_iso(at) if at else None)} "
           f"where id = '{app}'")


def _founder_debt(pg: PgCluster, now: datetime) -> dict[str, Any]:
    """The founder's baseline row, with debts / unanswered summed over every
    row + unassigned (a debt of no earlier turn is unassigned). The archived
    founder-account messages are the owner's (``_owner_typed``)."""
    _owner_typed(pg)
    m = metrics(pg, now=now)
    out = _baseline(m)
    rows = m["rows"]
    out["debts"] = {"unanswered_over_10m": sum(r["debts"]["unanswered_over_10m"] for r in rows)
                    + m["unassigned"]["unanswered_over_10m"]}
    out["response"] = {**out["response"],
                       "unanswered": sum(r["response"]["unanswered"] for r in rows)
                       + m["unassigned"]["unanswered"]}
    return out


def test_ack_bound_by_msg_id_on_the_app_suppresses_the_debt(pg: PgCluster,
                                                           ids: dict[str, str]) -> None:
    """The watcher's verdict on the application (as /debts), bound to the
    person's latest message, is the acknowledgement."""
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", _iso(T0)))
    _ack(pg, fx.APP_GLEB, msg=10)
    f = _founder_debt(pg, T0 + timedelta(hours=1))
    assert f["debts"]["unanswered_over_10m"] == 0 and f["response"]["unanswered"] == 0


@pytest.mark.parametrize("acked_chat", ["anna", "second"])
def test_two_chats_in_the_latest_second_keep_the_debt(pg: PgCluster, ids: dict[str, str],
                                                      acked_chat: str) -> None:
    """The person wrote in two chats in the same latest
    second – an ack bound to either chat's message is ambiguous (/debts binds
    nothing): the debt stays."""
    second_app = "00000000-0000-4000-8000-0000000aa0f2"
    pg.sql(f"insert into crm_person_owners (kind, value, person_id, basis) values "
           f"('tg_id', '202', '{ids['anna']}', 'manual')")
    pg.sql(fx.app_sql(second_app, name="Анна", email="anna@new.example", tg=202,
                      created="2026-11-02T10:00:00+00:00"))
    pg.sql("select crm_link_batch(1000, true)")
    assert pg.value("select crm_person_root(person_id) from crm_person_links where "
                    f"source_table = 'crm_applications' and source_id = '{second_app}'") \
        == ids["anna"]
    pg.sql(fx.dm_sql(fx.TG_ANNA, 40, "lead", "Спасибо", _iso(T0))
           + fx.dm_sql(202, 5, "lead", "А где ссылка?", _iso(T0)))
    if acked_chat == "anna":
        _ack(pg, fx.APP_ANNA, msg=40)
        pg.sql(f"insert into crm_reply_verdicts (tg_id, inbound_msg_id, needs_reply) "
               f"values ({fx.TG_ANNA}, 40, false)")
    else:
        _ack(pg, second_app, msg=5)
        pg.sql("insert into crm_reply_verdicts (tg_id, inbound_msg_id, needs_reply) "
               "values (202, 5, false)")
    f = _founder_debt(pg, T0 + timedelta(hours=1))
    assert f["debts"]["unanswered_over_10m"] == 1


def test_stale_or_outrun_ack_keeps_the_debt(pg: PgCluster, ids: dict[str, str]) -> None:
    """A verdict on an older message, or an inbound stamp newer than the
    archive (the watcher saw a later message), binds nothing: the debt stays."""
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", _iso(T0))
           + fx.dm_sql(fx.TG_GLEB, 11, "lead", "А скидка?", _iso(T0 + timedelta(seconds=30))))
    _ack(pg, fx.APP_GLEB, msg=10)                                 # stale
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 1
    _ack(pg, fx.APP_GLEB, msg=11)                                 # bound: suppressed
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 0
    pg.sql("update crm_applications set last_lead_msg_at = "
           f"'{_iso(T0 + timedelta(minutes=2))}' where id = '{fx.APP_GLEB}'")
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 1


def test_watcher_outbound_stamp_clears_the_debt_not_the_response(pg: PgCluster,
                                                                 ids: dict[str, str]) -> None:
    """The person wrote at 10:00 (archived); the watcher's
    stamp says we wrote at 10:01 (last_founder_msg_at, no archived message):
    no debt – yet no attributed turn nor response time is invented."""
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Вопрос", _iso(T0)))
    pg.sql(f"update crm_applications set last_founder_msg_at = "
           f"'{_iso(T0 + timedelta(minutes=1))}' where id = '{fx.APP_GLEB}'")
    f = _founder_debt(pg, T0 + timedelta(hours=1))
    assert f["debts"]["unanswered_over_10m"] == 0
    assert f["response"]["answered"] == 0 and f["sends"]["sent"] == 0
    # A later message after the stamp is owed again.
    pg.sql(fx.dm_sql(fx.TG_GLEB, 11, "lead", "Ау?", _iso(T0 + timedelta(minutes=5))))
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 1


def test_debt_ten_minute_boundary(pg: PgCluster, ids: dict[str, str]) -> None:
    """A debt is >= 10 minutes old (/debts age_minutes >= 10)."""
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Вопрос", _iso(T0)))
    exact = _founder_debt(pg, T0 + timedelta(minutes=10))
    assert exact["debts"]["unanswered_over_10m"] == 1
    young = _founder_debt(pg, T0 + timedelta(minutes=9, seconds=59))
    assert young["debts"]["unanswered_over_10m"] == 0


def test_telegram_ack_never_hides_an_email_inbound(pg: PgCluster, ids: dict[str, str]) -> None:
    """A Telegram acknowledgement suppresses only Telegram inbound; the
    person's later e-mail stays owed."""
    send(pg, ids["gleb"], "seller", T0 - timedelta(hours=1))
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", _iso(T0)))
    _ack(pg, fx.APP_GLEB, msg=10)
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 0
    inbound(pg, ids["gleb"], T0 + timedelta(minutes=1))
    m = metrics(pg, now=T0 + timedelta(hours=1))
    assert row(m, "seller")["debts"]["unanswered_over_10m"] == 1


def test_cross_chat_same_second_is_no_response(pg: PgCluster, ids: dict[str, str]) -> None:
    """F2 ordering: chat A's inbound and chat B's turn in one second,
    both chats ending that second with an inbound – B's turn is no answer to A
    (_after). A later genuine reply answers from A's inbound (the earliest still
    unanswered), once."""
    pg.sql(f"insert into crm_person_owners (kind, value, person_id, basis) values "
           f"('tg_id', '202', '{ids['anna']}', 'manual')")
    # Chat A = 202 (sorts before chat B = Anna's 7101 in that second).
    pg.sql(fx.dm_sql(202, 5, "lead", "Вопрос А", _iso(T0))
           + fx.dm_sql(fx.TG_ANNA, 40, "founder", "Привет Б", _iso(T0))
           + fx.dm_sql(fx.TG_ANNA, 41, "lead", "Вопрос Б", _iso(T0)))
    f = _founder_debt(pg, T0 + timedelta(minutes=30))
    assert f["response"]["answered"] == 0
    assert f["response"]["unanswered"] == 1
    pg.sql(fx.dm_sql(202, 6, "founder", "Ответ", _iso(T0 + timedelta(minutes=5))))
    f = _founder_debt(pg, T0 + timedelta(minutes=30))
    assert f["response"]["answered"] == 1 and f["response"]["median_s"] == 300
    assert f["response"]["unanswered"] == 0


def test_ack_sees_the_chats_of_merged_people(pg: PgCluster, ids: dict[str, str]) -> None:
    """The evidence covers every chat of the person's closure – a
    merged person's chat whose application stamps a newer inbound unbinds the
    ack on the root's chat (/debts: crm_people_tg_ids of the whole chain)."""
    pg.sql(fx.dm_sql(fx.TG_GLEB, 10, "lead", "Спасибо", _iso(T0)))
    _ack(pg, fx.APP_GLEB, msg=10)
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 0
    pg.sql(f"update crm_people set merged_into = '{ids['gleb']}' where id = '{ids['boris']}'")
    pg.sql("insert into crm_person_owners (kind, value, person_id, basis) "
           f"select 'tg_id', '{fx.TG_BORIS}', '{ids['boris']}', 'manual' where not exists "
           f"(select 1 from crm_person_owners where kind = 'tg_id' and value = '{fx.TG_BORIS}')")
    pg.sql("update crm_applications set last_lead_msg_at = "
           f"'{_iso(T0 + timedelta(minutes=2))}' where id = '{fx.APP_BORIS}'")
    assert _founder_debt(pg, T0 + timedelta(hours=1))["debts"]["unanswered_over_10m"] == 1


# ── crm:founder is never an agent key's ────────────────────


def test_h1_an_agent_key_never_holds_crm_founder(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    agent = pg.value("select id from crm_agents where name = 'seller'")
    # Linked to the agent, or unlinked of the agent's name: refused by the table.
    for name, link in (("seller-x", agent), ("seller", "null")):
        res = pg.sql("insert into crm_api_keys (name, key_sha256, scopes, agent_id) values "
                     f"('{name}', '{_sha(name)}', '{{crm:read,crm:founder}}', {link})",
                     check=False)
        assert res.returncode != 0 and "crm:founder" in res.stderr, (name, res.stderr)
    # A key of the agent gaining the scope later: refused too.
    issue(pg, "seller", "k1", ["crm:read"], key_name="seller-k")
    res = pg.sql("update crm_api_keys set scopes = '{crm:read,crm:founder}' "
                 "where name = 'seller-k'", check=False)
    assert res.returncode != 0
    # A key of nobody (the founder proxy, stored by hand) holds it; a revoked
    # founder key of an agent's name stays storable (history).
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('owner-screen', '{_sha('proxy')}', '{{crm:read,crm:founder}}')")
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes, agent_id, revoked_at) "
           f"values ('seller-old', '{_sha('old')}', '{{crm:founder}}', {agent}, now())")


def test_h1_agent_cannot_be_registered_under_a_founder_key_name(pg: PgCluster,
                                                                ids: dict[str, str]) -> None:
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('boss', '{_sha('boss')}', '{{crm:read,crm:founder}}')")
    out = create(pg, "boss")
    assert out["http"] == 409 and out["error"] == "FOUNDER_KEY_NAME", out
    assert pg.value("select count(*) from crm_agents") == "0"
    # Revoked: the name is free.
    pg.sql("update crm_api_keys set revoked_at = now() where name = 'boss'")
    assert create(pg, "boss")["http"] == 201


def test_h1_registry_writes_refuse_an_agent_actor(pg: PgCluster, ids: dict[str, str]) -> None:
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-k")
    for actor in ("seller-k", "seller"):      # its table key, an env key of its name
        ctx = q({"actor": actor, "actor_sha8": "abcdef01"})
        calls = {
            "create": f"crm_agent_create({q({'name': 'other'})}, {ctx})",
            "update": f"crm_agent_update('seller', {q({'status': 'paused'})}, {ctx})",
            "issue": f"crm_agent_issue_key('seller', "
                     f"{q({'sha256': _sha('k2'), 'scopes': ['crm:read']})}, {ctx})",
            "revoke": f"crm_agent_revoke_key('seller', 'seller-k', '{{}}', {ctx})",
            "assign": f"crm_agent_assign('seller', {q({'skills': []})}, {ctx})",
        }
        for what, call in calls.items():
            out = js(pg, f"select {call}::text")
            assert out["http"] == 403 and out["error"] == "FOUNDER_KEY_REQUIRED", (actor, what)
    assert pg.value("select count(*) from crm_agents") == "1"
    assert pg.value("select count(*) from crm_api_keys where revoked_at is null") == "1"
    assert pg.value("select status from crm_agents where name = 'seller'") == "active"


def test_h1_key_lookup_strips_crm_founder_from_an_agent_key(pg: PgCluster,
                                                           ids: dict[str, str]) -> None:
    create(pg, "seller")
    # Stored past the table's trigger (a row from before): the lookup still
    # never hands the scope to an agent key.
    pg.sql("set session_replication_role = replica; "
           "insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('seller', '{_sha('legacy')}', '{{crm:read,crm:founder}}'); "
           "set session_replication_role = origin;")
    look = js(pg, f"select crm_key_lookup('{_sha('legacy')}')::text")
    assert look["key"]["agent"] is True and look["key"]["scopes"] == ["crm:read"]
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('owner-screen', '{_sha('proxy')}', '{{crm:read,crm:founder}}')")
    look = js(pg, f"select crm_key_lookup('{_sha('proxy')}')::text")
    assert look["key"]["agent"] is False
    assert look["key"]["scopes"] == ["crm:read", "crm:founder"]
    # An env key: whether its name is an agent's.
    assert js(pg, f"select crm_key_lookup('{_sha('x')}', 'seller')::text")[
        "env_agent"] is True
    assert js(pg, f"select crm_key_lookup('{_sha('x')}', 'owner-screen')::text")[
        "env_agent"] is False
    assert js(pg, f"select crm_key_lookup('{_sha('x')}')::text")["env_agent"] is False


def test_h1_override_permit_of_an_agent_key_is_refused(pg: PgCluster,
                                                      ids: dict[str, str]) -> None:
    create(pg, "seller")

    def permit(key: str) -> Any:
        return pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, "
                      "channel, text_sha256, override_reason, expires_at) values "
                      f"('{ids['anna']}', '{key}', 'reply', 'override', 'email', "
                      f"'{_sha('t')}', 'x', now() + interval '1 hour')", check=False)

    res = permit("seller")
    assert res.returncode != 0 and "crm:founder" in res.stderr
    assert permit("owner-screen").returncode == 0


def test_h1_a_founder_event_of_an_agent_key_is_refused(pg: PgCluster,
                                                      ids: dict[str, str]) -> None:
    """A founder decision / override reservation journaled under an agent key:
    the stamp refuses it (the backend never sends one)."""
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-k")
    for actor in ("seller", "seller-k"):
        res = pg.sql("insert into crm_events (person_id, kind, actor, actor_kind, payload) "
                     f"values ('{ids['anna']}', 'status_changed', '{actor}', 'founder', "
                     "'{}'::jsonb)", check=False)
        assert res.returncode != 0 and "never acts as the founder" in res.stderr, actor
    # The founder proxy and the agent's own (agent) rows are journaled.
    event(pg, ids["anna"], "status_changed", "owner-screen", T0, actor_kind="founder")
    event(pg, ids["anna"], "note_added", "seller-k", T0)

# ── The origin of an unlogged outbound ─────────────────────


def _hand_reply(pg: PgCluster) -> int:
    """Boris writes; a founder-account message no permit claims follows; the
    reconciliation of makes it an unlogged row (chat Boris). → its id."""
    pg.sql(fx.dm_sql(fx.TG_BORIS, 10, "lead", "Здравствуйте", _iso(T0))
           + fx.dm_sql(fx.TG_BORIS, 11, "founder", "Добрый день", _iso(T0 + timedelta(minutes=2))))
    msgs = [{"chat_tg_id": fx.TG_BORIS, "msg_id": 11, "author": "founder",
             "sent_at": _iso(T0 + timedelta(minutes=2)), "text_sha256": _sha("Добрый день")}]
    out = js(pg, f"select crm_reconcile({q(msgs)}, {q({'now': _iso(T0 + timedelta(hours=1))})})"
                 "::text")
    assert out["unlogged"] == 1, out
    return int(pg.value("select id from crm_unlogged where msg_id = 11"))


def mark(pg: PgCluster, msg: int = 11, actor: str = "owner-screen") -> dict[str, Any]:
    return js(pg, f"select crm_unlogged_mark_mine({fx.TG_BORIS}, {msg}, "
                  f"{q({'actor': actor})})::text")


def test_c2_unclaimed_founder_message_is_unknown_not_the_founder(pg: PgCluster,
                                                                 ids: dict[str, str]) -> None:
    unlogged = _hand_reply(pg)
    assert pg.value(f"select origin from crm_unlogged where id = {unlogged}") == "unknown"
    m = metrics(pg)
    unknown = row(m, "unknown")
    assert unknown["actor_kind"] == "unknown" and unknown["baseline"] is False
    assert unknown["registered"] is False
    assert unknown["response"]["answered"] == 1 and unknown["sends"]["sent"] == 1
    assert row(m, "founder")["response"]["answered"] == 0
    # The owner says «mine»: the founder's, the row closed (no /debts item).
    out = mark(pg)
    assert out["http"] == 200 and out["body"]["origin"] == "owner"
    assert out["body"]["changed"] is True and out["body"]["person_id"] == ids["boris"]
    assert mark(pg)["body"]["changed"] is False
    m = metrics(pg)
    assert row(m, "founder")["response"]["answered"] == 1
    assert not [r for r in m["rows"] if r["agent"] == "unknown"]
    got = js(pg, "select crm_unlogged_open(null, null, 10)::text")
    assert got["total"] == 0
    assert pg.value(f"select origin_set_by from crm_unlogged where id = {unlogged}") \
        == "owner-screen"


def test_c2_mark_mine_needs_a_non_agent_key(pg: PgCluster, ids: dict[str, str]) -> None:
    unlogged = _hand_reply(pg)
    create(pg, "seller")
    out = mark(pg, actor="seller")
    assert out["http"] == 403 and out["error"] == "FOUNDER_KEY_REQUIRED"
    assert pg.value(f"select origin from crm_unlogged where id = {unlogged}") == "unknown"
    assert mark(pg, msg=999999)["error"] == "UNLOGGED_NOT_FOUND"


def test_c2_a_permit_claim_records_origin_permit(pg: PgCluster, ids: dict[str, str]) -> None:
    unlogged = _hand_reply(pg)
    send(pg, ids["boris"], "seller", T0 + timedelta(minutes=2))
    permit = pg.value("select id from crm_contact_permits limit 1")
    # As the reconcile / finish do when a permit claims the message later.
    pg.sql(f"update crm_unlogged set resolved_at = now(), resolved_by = '{permit}' "
           f"where id = {unlogged}")
    assert pg.value(f"select origin from crm_unlogged where id = {unlogged}") == "permit"
    out = mark(pg)
    assert out["http"] == 409 and out["error"] == "UNLOGGED_CLAIMED"


def test_c2_mark_mine_refuses_a_message_a_permit_names(pg: PgCluster,
                                                      ids: dict[str, str]) -> None:
    """A permit carries the message in its msg_ids but the row is still open:
    the agent's send, not the owner's."""
    unlogged = _hand_reply(pg)
    send(pg, ids["boris"], "seller", T0 + timedelta(minutes=2))
    pg.sql("update crm_contact_permits set channel = 'founder_dm', "
           f"chat_tg_id = {fx.TG_BORIS}, msg_ids = array[11]::bigint[]")
    out = mark(pg)
    assert out["http"] == 409 and out["error"] == "UNLOGGED_CLAIMED", out
    assert pg.value(f"select origin from crm_unlogged where id = {unlogged}") == "unknown"


# ── ──


def _held(pg: PgCluster, sql: str) -> Any:
    """``sql`` in a second session whose transaction stays open 1.5 s after it
    ran (it is sleeping: every statement before the sleep is done)."""
    import subprocess

    from tests.pgrest_harness import PG_BIN
    proc = subprocess.Popen(
        [str(PG_BIN / "psql"), "-h", str(pg.socket_dir), "-U", "postgres", "-d", pg.db,
         "-v", "ON_ERROR_STOP=1", "-At", "-c", f"begin; {sql}; select pg_sleep(1.5); commit;"],
        env=pg.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 10
    while pg.value("select count(*) from pg_stat_activity where wait_event = 'PgSleep' "
                   "and pid <> pg_backend_pid()") == "0":
        assert proc.poll() is None, proc.stderr.read() if proc.stderr else ""
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return proc


def _founder_row(name: str, secret: str) -> str:
    return ("insert into crm_api_keys (name, key_sha256, scopes) values "
            f"('{name}', '{_sha(secret)}', '{{crm:contact,crm:founder}}')")


@pytest.mark.parametrize("write", ["insert", "scopes", "rename"])
def test_f1_founder_key_write_waits_for_a_concurrent_agent_create(pg: PgCluster,
                                                                  ids: dict[str, str],
                                                                  write: str) -> None:
    """The agent create passed its founder-name check and is uncommitted; a
    key write that would leave an active unlinked crm:founder row of that name
    (an insert, a scope grant, a rename) waits for it and is refused – never
    both committed (an agent key holding crm:founder)."""
    pg.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
           f"('racer', '{_sha('plain')}', '{{crm:contact}}'), "
           f"('elsewhere', '{_sha('else')}', '{{crm:contact,crm:founder}}')")
    stmt = {"insert": _founder_row("racer", "race-founder"),
            "scopes": "update crm_api_keys set scopes = '{crm:contact,crm:founder}' "
                      "where name = 'racer'",
            "rename": "delete from crm_api_keys where name = 'racer'; "
                      "update crm_api_keys set name = 'racer' where name = 'elsewhere'"}[write]
    if write == "insert":
        pg.sql("delete from crm_api_keys where name = 'racer'")
    held = _held(pg, f"select crm_agent_create({q({'name': 'racer', 'owner': 'o'})}, "
                     f"{q(CTX)})")
    try:
        t = time.monotonic()
        res = pg.sql(f"begin; {stmt}; commit;", check=False)
        waited = time.monotonic() - t
    finally:
        assert held.wait(15) == 0, held.stderr.read() if held.stderr else ""
    assert res.returncode != 0 and "crm:founder" in res.stderr, (write, res.stdout, res.stderr)
    assert waited >= 0.5, waited                        # it waited for the agent create
    assert pg.value("select count(*) from crm_agents where name = 'racer'") == "1"
    assert pg.value("select count(*) from crm_api_keys where name = 'racer' "
                    "and revoked_at is null and 'crm:founder' = any (scopes)") == "0"


def test_f1_agent_create_waits_for_a_concurrent_founder_key_insert(pg: PgCluster,
                                                                  ids: dict[str, str]) -> None:
    """The other order: a founder key of the name is uncommitted; the agent
    create waits for it and answers 409 FOUNDER_KEY_NAME."""
    held = _held(pg, _founder_row("boss", "boss-secret"))
    try:
        t = time.monotonic()
        out = create(pg, "boss")
        waited = time.monotonic() - t
    finally:
        assert held.wait(15) == 0, held.stderr.read() if held.stderr else ""
    assert out["http"] == 409 and out["error"] == "FOUNDER_KEY_NAME", out
    assert waited >= 0.5, waited
    assert pg.value("select count(*) from crm_agents where name = 'boss'") == "0"


def test_f1_an_agent_row_written_by_hand_never_takes_a_founder_key_name(
        pg: PgCluster, ids: dict[str, str]) -> None:
    """Past crm_agent_create (an INSERT / a rename by hand) an agent row
    still never takes the name of an active founder key."""
    pg.sql(_founder_row("boss", "boss-secret"))
    res = pg.sql("insert into crm_agents (name, owner) values ('boss', 'o')", check=False)
    assert res.returncode != 0 and "crm:founder" in res.stderr, res.stderr
    pg.sql("insert into crm_agents (name, owner) values ('helper', 'o')")
    res = pg.sql("update crm_agents set name = 'boss' where name = 'helper'", check=False)
    assert res.returncode != 0 and "crm:founder" in res.stderr, res.stderr
    # A revoked founder key frees the name (as for crm_agent_create).
    pg.sql("update crm_api_keys set revoked_at = now() where name = 'boss'")
    pg.sql("update crm_agents set name = 'boss' where name = 'helper'")


def test_f1_founder_key_write_needs_read_committed(pg: PgCluster, ids: dict[str, str]) -> None:
    """The lock only serialises what a statement started after it sees: under
    REPEATABLE READ (one snapshot for the transaction) a founder key write and
    an agent create are refused, not left to interleave."""
    res = pg.sql("begin isolation level repeatable read; "
                 f"{_founder_row('rr-key', 'rr')}; commit;", check=False)
    assert res.returncode != 0 and "read committed" in res.stderr, res.stderr
    res = pg.sql("begin isolation level repeatable read; select crm_agent_create("
                 f"{q({'name': 'rr-agent', 'owner': 'o'})}, {q(CTX)}); commit;", check=False)
    assert res.returncode != 0 and "read committed" in res.stderr, res.stderr
    # Read committed, and a key without crm:founder at any level: as before.
    pg.sql(_founder_row("rc-key", "rc"))
    pg.sql("begin isolation level repeatable read; insert into crm_api_keys (name, "
           f"key_sha256, scopes) values ('rr-plain', '{_sha('p')}', '{{crm:read}}'); commit;")


def _reserved(pg: PgCluster, person: str, key: str) -> int:
    """A reserved e-mail contact event of ``key`` (permit + journal row) → its id."""
    ev = event(pg, person, "contact_reserved", key, T0, channel="email")
    pg.sql("insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
           "text_sha256, state, reserved_event_id, created_at, expires_at) values "
           f"('{person}', '{key}', 'reply', 'reply', 'email', '{_sha(str(uuid.uuid4()))}', "
           f"'reserved', {ev}, '{_iso(T0)}', '{_iso(T0 + timedelta(hours=1))}')")
    return ev


def _finish(pg: PgCluster, ev: int, key: str, founder_scope: bool) -> dict[str, Any]:
    ctx = {"actor": key, "actor_kind": "agent", "key_name": key,
           "founder_scope": founder_scope, "now": _iso(T0 + timedelta(minutes=1))}
    return js(pg, f"select crm_finish_contact({ev}, {q({'state': 'failed'})}, "
                  f"{q(ctx)})::text")


def test_f1_founder_scope_of_an_agent_key_never_finishes_another_keys_permit(
        pg: PgCluster, ids: dict[str, str]) -> None:
    """The SQL layer rechecks the caller: founder_scope of a key that
    is an agent's (its name, or its row's link) is ignored – another key's
    reservation stays 404 and unchanged. The founder proxy still finishes it."""
    create(pg, "seller")
    issue(pg, "seller", "k1", key_name="seller-k")
    ev = _reserved(pg, ids["anna"], "owner-key")
    for actor in ("seller", "seller-k"):
        out = _finish(pg, ev, actor, True)
        assert out["http"] == 404 and out["error"] == "CONTACT_EVENT_NOT_FOUND", (actor, out)
        assert _finish(pg, ev, actor, False)["http"] == 404
    assert pg.value(f"select state from crm_contact_permits where reserved_event_id = {ev}") \
        == "reserved"
    out = _finish(pg, ev, "owner-screen", True)
    assert out["http"] == 200 and out["body"]["state"] == "failed", out
    # The reserving key finishes its own (no founder scope needed).
    own = _reserved(pg, ids["anna"], "seller-k")
    assert _finish(pg, own, "seller-k", False)["http"] == 200


def _founder_dm_permit(pg: PgCluster, person: str, text: str) -> str:
    """An agent's founder_dm reservation of ``text`` made before Boris's
    msg 11 (T0 + 2 min) → its id."""
    ev = event(pg, person, "contact_reserved", "seller", T0 + timedelta(minutes=1),
               channel="founder_dm")
    return pg.value(
        "insert into crm_contact_permits (person_id, key_name, purpose, rule, channel, "
        "text_sha256, state, reserved_event_id, created_at, expires_at) values "
        f"('{person}', 'seller', 'reply', 'reply', 'founder_dm', '{_sha(text)}', 'reserved', "
        f"{ev}, '{_iso(T0 + timedelta(minutes=1))}', '{_iso(T0 + timedelta(minutes=20))}') "
        "returning id").splitlines()[0]


@pytest.mark.parametrize("claim", ["reconcile", "finish"])
def test_c2_a_permit_claim_after_the_owner_mark_records_origin_permit(
        pg: PgCluster, ids: dict[str, str], claim: str) -> None:
    """The «mine» mark committed first (the row closed, origin owner); a
    permit claims the message later through the real reconcile / finish:
    the row is the permit's (origin permit, resolved_by), not the owner's."""
    unlogged = _hand_reply(pg)
    assert mark(pg)["body"]["origin"] == "owner"
    permit = _founder_dm_permit(pg, ids["boris"], "Добрый день")
    if claim == "reconcile":
        msgs = [{"chat_tg_id": fx.TG_BORIS, "msg_id": 11, "author": "founder",
                 "sent_at": _iso(T0 + timedelta(minutes=2)), "text_sha256": _sha("Добрый день")}]
        out = js(pg, f"select crm_reconcile({q(msgs)}, "
                     f"{q({'now': _iso(T0 + timedelta(hours=2))})})::text")
        assert out["confirmed"] == 1, out
    else:
        ev = pg.value(f"select reserved_event_id from crm_contact_permits where id = "
                      f"'{permit}'")
        ctx = {"actor": "seller", "actor_kind": "agent", "key_name": "seller",
               "now": _iso(T0 + timedelta(hours=2))}
        out = js(pg, f"select crm_finish_contact({ev}, "
                     f"{q({'state': 'sent', 'chat_tg_id': fx.TG_BORIS, 'msg_ids': [11]})}, "
                     f"{q(ctx)})::text")
        assert out["http"] == 200 and out["body"]["state"] == "confirmed", out
    got = pg.value(f"select origin || '|' || coalesce(resolved_by::text, 'null') from crm_unlogged "
                   f"where id = {unlogged}")
    assert got == f"permit|{permit}", got


def test_c2_a_claim_waits_for_an_owner_mark_in_flight(pg: PgCluster, ids: dict[str, str]) -> None:
    """concurrent: the «mine» mark is uncommitted when an agent's PATCH sent
    claims the message; the claim waits for the person's lock and then gives
    the row to the permit (never an owner row a permit claims)."""
    unlogged = _hand_reply(pg)
    permit = _founder_dm_permit(pg, ids["boris"], "Добрый день")
    ev = pg.value(f"select reserved_event_id from crm_contact_permits where id = '{permit}'")
    held = _held(pg, f"select crm_unlogged_mark_mine({fx.TG_BORIS}, 11, "
                     f"{q({'actor': 'owner-screen'})})")
    try:
        ctx = {"actor": "seller", "actor_kind": "agent", "key_name": "seller",
               "now": _iso(T0 + timedelta(hours=2))}
        out = js(pg, f"select crm_finish_contact({ev}, "
                     f"{q({'state': 'sent', 'chat_tg_id': fx.TG_BORIS, 'msg_ids': [11]})}, "
                     f"{q(ctx)})::text")
    finally:
        assert held.wait(15) == 0, held.stderr.read() if held.stderr else ""
    assert out["http"] == 200 and out["body"]["state"] == "confirmed", out
    got = pg.value(f"select origin || '|' || coalesce(resolved_by::text, 'null') "
                   f"from crm_unlogged where id = {unlogged}")
    assert got == f"permit|{permit}", got


# ── ────────────────────────


