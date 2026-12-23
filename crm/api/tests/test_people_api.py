"""The people-layer admin API /crm/people-layer/*: the card, resolve, review, health
and the owner-only merge / unmerge. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_keys, crm_people_api, db, main, ratelimit
from app.config import settings
from app.errors import register_error_handlers
from tests.pgrest_harness import PgCluster, PgRestStub

_RESET = ("set session_replication_role = replica; truncate crm_person_merges, crm_person_pair_decisions, "
          "crm_identity_conflict_claimants, crm_identity_conflicts, crm_person_link_events, "
          "crm_person_links, crm_person_owners, crm_person_identities, "
          "crm_person_resolve_errors, crm_people, crm_bot_users, crm_applications, "
          "crm_waitlist, crm_registrations cascade; "
          "set session_replication_role = origin; "
          "update crm_linker_state set watermark = null, last_full_at = null, "
          "last_run_at = null, last_counts = '{}'; update crm_linker_config set enabled = true;")

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_people_api.router)
client = TestClient(app)

_KEY = "k" * 40
_BASE = "/crm/people-layer"
_OWNER = 900000001


def _h(key: str = _KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "founder_tg_id", _OWNER)
    monkeypatch.setattr(settings, "crm_keys",
                        f"owner:{hashlib.sha256(_KEY.encode()).hexdigest()}:crm:read|crm:founder")
    crm_keys._LOOKUP_CACHE.clear()
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    ratelimit._rl_hits.clear()


@pytest.fixture(scope="module")
def cluster(pg: PgCluster) -> PgCluster:
    return pg


@pytest.fixture
def stub(cluster: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[PgRestStub]:
    cluster.sql(_RESET)
    with PgRestStub(cluster) as s:
        monkeypatch.setattr(db.settings, "postgrest_url", s.url)
        yield s


def _seed(pg: PgCluster) -> dict[str, str]:
    """A Telegram person (bot + application) and an e-mail-only one (waitlist +
    webinar on one address), linked by one full pass."""
    pg.sql("insert into crm_bot_users (tg_id) values (9001)")
    app_id = pg.value("insert into crm_applications (name, email, consent_at, tg_id, "
                      "tg_linked_at) values ('Анна', 'anna.tg@example.com', now(), 9001, now()) "
                      "returning id").splitlines()[0]
    wl = pg.value("insert into crm_waitlist (name, email) "
                  "values ('Вика', 'vika.mail@example.com') returning id").splitlines()[0]
    pg.sql("insert into crm_registrations (event, source, email, consent_at) "
           "values ('webinar-1', 'web', 'vika.mail@example.com', now())")
    pg.sql("select crm_link_batch(1000, true)")
    tg_p = pg.value("select person_id from crm_person_owners where value = '9001'")
    mail_p = pg.value("select person_id from crm_person_links "
                      f"where source_table = 'crm_waitlist' and source_id = '{wl}'")
    return {"app": app_id, "wl": wl, "tg_p": tg_p, "mail_p": mail_p}


def _rpcs(s: PgRestStub) -> list[str]:
    return [c.table for c in s.calls if c.table != "crm_key_lookup"]


def test_key_is_required_and_router_is_mounted(stub: PgRestStub) -> None:
    real = TestClient(main.app)
    for path in ("/people/resolve?tg_id=1", f"/people/{uuid.uuid4()}", "/review",
                 "/linker/health"):
        assert real.get(_BASE + path).status_code == 401, path
        assert client.get(_BASE + path, headers=_h("x" * 40)).status_code == 401, path
    assert real.post(_BASE + "/people/merge", json={}).status_code == 401


def test_card_masks_every_email(cluster: PgCluster, stub: PgRestStub) -> None:
    ids = _seed(cluster)
    r = client.get(f"{_BASE}/people/{ids['tg_p']}", headers=_h())
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    card = r.json()
    assert card["person_id"] == ids["tg_p"] and card["merged"] is False
    assert {x["source_table"] for x in card["links"]} == {"crm_bot_users",
                                                         "crm_applications"}
    assert "anna.tg@example.com" not in r.text
    assert {i["value"] for i in card["identities"] if i["kind"] == "email"} == {
        "an***@ex***.com"}
    assert _rpcs(stub) == ["crm_person_card"]
    assert client.get(f"{_BASE}/people/{uuid.uuid4()}", headers=_h()).status_code == 404
    assert client.get(f"{_BASE}/people/not-a-uuid", headers=_h()).status_code == 400


def test_resolve(cluster: PgCluster, stub: PgRestStub) -> None:
    ids = _seed(cluster)
    r = client.get(f"{_BASE}/people/resolve", params={"tg_id": 9001}, headers=_h())
    assert r.json() == {"person_id": ids["tg_p"], "rule": "tg_owner:verified_tg"}
    r = client.get(f"{_BASE}/people/resolve", params={"application_id": ids["app"]},
                   headers=_h())
    assert r.json() == {"person_id": ids["tg_p"], "rule": "row_tg"}
    # A typed e-mail: candidates only, never a person by itself.
    r = client.get(f"{_BASE}/people/resolve", params={"email": "Vika.Mail@example.com"},
                   headers=_h())
    assert r.json() == {"person_id": None, "rule": None, "candidates": [ids["mail_p"]]}
    assert client.get(f"{_BASE}/people/resolve", params={"tg_id": 1, "email": "a@b.cd"},
                      headers=_h()).status_code == 400
    assert client.get(f"{_BASE}/people/resolve", headers=_h()).status_code == 400
    assert client.get(f"{_BASE}/people/resolve", params={"order_id": "x"},
                      headers=_h()).status_code == 400
    assert set(_rpcs(stub)) == {"crm_person_resolve"}


def test_review_and_health(cluster: PgCluster, stub: PgRestStub) -> None:
    _seed(cluster)
    cluster.sql("insert into crm_applications (name, email, consent_at, tg_id, tg_linked_at) "
                "values ('Б', 'vika.mail@example.com', now(), 9002, now())")
    cluster.sql("select crm_link_batch(1000, true)")
    r = client.get(f"{_BASE}/review", headers=_h())
    items = r.json()["items"]
    assert len(items) == 1 and items[0]["value"] == "vi***@ex***.com"
    assert items[0]["reason"] == "email_candidate" and len(items[0]["claimants"]) == 2
    assert "vika.mail@example.com" not in r.text
    h = client.get(f"{_BASE}/linker/health", headers=_h()).json()
    assert h["enabled"] is True and h["open_conflicts"] == 1 and h["people"] == 3
    assert set(_rpcs(stub)) == {"crm_review_list", "crm_linker_health"}


def test_merge_and_unmerge_are_owner_only(cluster: PgCluster, stub: PgRestStub) -> None:
    ids = _seed(cluster)
    body: dict[str, Any] = {"winner": ids["tg_p"], "loser": ids["mail_p"], "actor_tg": 42}
    r = client.post(f"{_BASE}/people/merge", headers=_h(), json=body)
    assert r.status_code == 403 and r.json()["error"]["code"] == "OWNER_ONLY"
    assert _rpcs(stub) == []
    r = client.post(f"{_BASE}/people/merge", headers=_h(), json={**body, "actor_tg": _OWNER})
    res = r.json()
    assert res["status"] == "merged" and res["links_moved"] == 2
    assert cluster.value("select actor from crm_person_merges") == f"owner:{_OWNER}"
    card = client.get(f"{_BASE}/people/{ids['mail_p']}", headers=_h()).json()
    assert card["person_id"] == ids["tg_p"] and card["merged"] is True
    again = client.post(f"{_BASE}/people/merge", headers=_h(),
                        json={**body, "actor_tg": _OWNER}).json()
    assert again["status"] == "refused"
    r = client.post(f"{_BASE}/people/unmerge", headers=_h(),
                    json={"merge_id": res["merge_id"], "actor_tg": 42})
    assert r.status_code == 403
    r = client.post(f"{_BASE}/people/unmerge", headers=_h(),
                    json={"merge_id": res["merge_id"], "actor_tg": _OWNER})
    assert r.json()["status"] == "undone"
    assert cluster.value("select person_id from crm_person_links where source_table = "
                         f"'crm_waitlist' and source_id = '{ids['wl']}'") == ids["mail_p"]
    r = client.post(f"{_BASE}/people/unmerge", headers=_h(),
                    json={"merge_id": res["merge_id"], "actor_tg": _OWNER})
    assert r.json()["reasons"] == [{"code": "already_undone"}]
    bad = client.post(f"{_BASE}/people/merge", headers=_h(),
                      json={**body, "winner": "nope", "actor_tg": _OWNER})
    assert bad.status_code == 400


def test_db_failure_is_a_503_without_details(cluster: PgCluster, stub: PgRestStub) -> None:
    cluster.sql("alter function crm_linker_health() rename to crm_linker_health_x")
    try:
        r = client.get(f"{_BASE}/linker/health", headers=_h())
        assert r.status_code == 503 and r.json()["error"]["code"] == "CRM_UNAVAILABLE"
    finally:
        cluster.sql("alter function crm_linker_health_x() rename to crm_linker_health")


def test_only_people_functions_are_called() -> None:
    with pytest.raises(ValueError):
        asyncio.run(db.crm_people_rpc("crm_record_order_payment", {}))


def test_validation_errors_never_echo_emails(stub: PgRestStub) -> None:
    # FastAPI's error items carry the rejected value (`input`);
    # only loc/msg/type may leave.
    long_mail = "secret.person." + "x" * 240 + "@example.com"
    r = client.get(f"{_BASE}/people/resolve", params={"email": long_mail}, headers=_h())
    assert r.status_code == 400 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "secret.person" not in r.text
    reason = "склеил по secret.person@example.com " + "x" * 300
    body: dict[str, Any] = {"winner": str(uuid.uuid4()), "loser": str(uuid.uuid4()),
                            "actor_tg": _OWNER, "reason": reason}
    r = client.post(f"{_BASE}/people/merge", headers=_h(), json=body)
    assert r.status_code == 400 and "secret.person" not in r.text
    # A missing field: the default item would echo the WHOLE body.
    r = client.post(f"{_BASE}/people/merge", headers=_h(),
                    json={"winner": "secret.person@example.com", "actor_tg": _OWNER})
    assert r.status_code == 400 and "secret.person" not in r.text
    r = client.post(f"{_BASE}/people/unmerge", headers=_h(),
                    json={"merge_id": "secret.person@example.com", "actor_tg": _OWNER})
    assert r.status_code == 400 and "secret.person" not in r.text
    assert all(set(d) <= {"loc", "msg", "type"} for d in r.json()["error"]["details"])


def test_transport_error_is_a_503(monkeypatch: pytest.MonkeyPatch) -> None:
    # Nothing listens on the discard port: httpx raises ConnectError (a
    # RequestError, not a status error) – still 503, retry the whole call.
    monkeypatch.setattr(db.settings, "postgrest_url", "http://127.0.0.1:9")
    r = client.get(f"{_BASE}/linker/health", headers=_h())
    assert r.status_code == 503 and r.json()["error"]["code"] == "CRM_UNAVAILABLE"


def test_merge_reports_the_prior_pair_decision(cluster: PgCluster, stub: PgRestStub) -> None:
    ids = _seed(cluster)
    a, b = sorted([ids["tg_p"], ids["mail_p"]])
    cluster.sql("insert into crm_person_pair_decisions (person_a, person_b, decision, "
                f"decided_by) values ('{a}', '{b}', 'kept_apart', 'owner:{_OWNER}')")
    r = client.post(f"{_BASE}/people/merge", headers=_h(),
                    json={"winner": ids["tg_p"], "loser": ids["mail_p"], "actor_tg": _OWNER})
    res = r.json()
    assert res["status"] == "merged"
    assert res["prior_decision"]["decision"] == "kept_apart"
    assert res["prior_decision"]["decided_by"] == f"owner:{_OWNER}"
