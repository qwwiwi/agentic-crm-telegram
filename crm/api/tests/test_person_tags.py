"""Tags on a person: an e-mail-only person gets a tag, the store of contributions
(``tg:<id>`` mirrors crm_lead_tags 1:1, ``person:<id>`` is put on a person directly), the
backfill and its check, merge / unmerge, races. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import crm_api, crm_intake, crm_keys, crm_write, db, ratelimit
from app.config import settings
from app.crm_lead_tags import normalize_tag
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PG_BIN, PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_write.router)
app.include_router(crm_api.router)
app.include_router(crm_intake.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_AGENT = "crmkey_test_alpha_secret"


def _h(idem: str | None = "new") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {_AGENT}"}
    if idem is not None:
        headers["Idempotency-Key"] = str(uuid.uuid4()) if idem == "new" else idem
    return headers


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", True)
    monkeypatch.setattr(settings, "crm_keys",
                        f"alpha:{hashlib.sha256(_AGENT.encode()).hexdigest()}"
                        ":crm:read|crm:write")
    monkeypatch.setattr(settings, "crm_keys", f"{settings.crm_keys},{fx.BOT_ENTRY}")
    monkeypatch.setattr(settings, "founder_tg_id", fx.FOUNDER)
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", "", raising=False)
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    # A pinned clock: one pinned clock.
    ratelimit._rl_hits.clear()
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    crm_keys._LOOKUP_CACHE.clear()


@pytest.fixture
def people(pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    ids = fx.seed(pg)
    with PgRestStub(pg) as stub:
        monkeypatch.setattr(db.settings, "postgrest_url", stub.url)
        yield ids


def _q(pg: PgCluster, sql: str) -> Any:
    out = pg.value(sql)
    return json.loads(out) if out[:1] in ("{", "[") else out


def _legacy_set(pg: PgCluster) -> set[tuple[Any, ...]]:
    """``('tg:'||tg, kind, tag, origin, set_by, created_at, updated_at)`` of the schema."""
    rows = _q(pg, "select coalesce(json_agg(json_build_array('tg:' || tg_id, kind, tag, "
                  "origin, set_by, created_at, updated_at)), '[]') from crm_lead_tags")
    return {tuple(r) for r in rows}


def _mirror_set(pg: PgCluster) -> set[tuple[Any, ...]]:
    """The ``tg:`` contributions of the person-native store, same columns."""
    rows = _q(pg, "select coalesce(json_agg(json_build_array(source_key, kind, tag, origin, "
                  "set_by, created_at, updated_at)), '[]') from crm_person_tag_sources "
                  "where source_key like 'tg:%'")
    return {tuple(r) for r in rows}


def _card_tags(pid: str) -> set[tuple[str, str, str]]:
    r = client.get(f"{_BASE}/persons/{pid}", headers=_h(None))
    assert r.status_code == 200, r.text
    return {(t["kind"], t["tag"], t["origin"]) for t in r.json()["tags"]}


def _listed(tag: str) -> set[str]:
    crm_api._SNAPSHOT_CACHE.clear()
    r = client.get(f"{_BASE}/persons", params={"tag": tag}, headers=_h(None))
    assert r.status_code == 200, r.text
    return {i["person_id"] for i in r.json()["items"]}


def _legacy_auto(pg: PgCluster, tg: int, kinds: list[str], tags: list[tuple[str, str]]) -> None:
    """A tagger's set of automatic tags of these kinds (written by SQL)."""
    item = {"tg_id": tg, "kinds": kinds, "tags": [{"kind": k, "tag": t} for k, t in tags]}
    pg.sql(f"select crm_lead_tags_replace_auto({fx._lit(json.dumps([item]))}::jsonb, 'tagger')")


def _legacy_manual(pg: PgCluster, tg: int, kind: str, tag: str, action: str = "add") -> None:
    """One manual tag of a Telegram id, the way ``db.crm_lead_tag_manual`` writes it."""
    pg.sql(f"select crm_lead_tag_manual({tg}, '{kind}', '{tag}', '{action}', "
           f"'owner:{fx.FOUNDER}')")


def _tags(pid: str, body: dict[str, Any]) -> Any:
    return client.post(f"{_BASE}/persons/{pid}/tags", json=body, headers=_h())


# ── e-mail-only person ───────────────────────────────────────────────────────

def test_email_only_person_gets_a_tag(people: dict[str, str], pg: PgCluster) -> None:
    vera = people["vera"]
    body = {"add": [{"kind": "custom", "tag": "VIP"}, {"kind": "pain", "tag": "продажи"}]}
    r = _tags(vera, body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["person_id"] == vera
    assert [t["tag"] for t in out["added"]] == ["vip", "продажи"] and out["removed"] == []
    # Same row shape as the Telegram rows of the answer; no tg_id here.
    assert {(t["tg_id"], t["kind"], t["tag"], t["origin"]) for t in out["tags"]} == {
        (None, "custom", "vip", "manual"), (None, "pain", "продажи", "manual")}
    assert all(set(t) == {"tg_id", "kind", "tag", "origin", "set_by", "created_at",
                          "updated_at"} for t in out["tags"])
    assert all(t["set_by"] == "crm:alpha" for t in out["tags"])
    stored = _q(pg, "select json_agg(json_build_array(source_key, person_id, tg_id, origin) "
                    "order by tag) from crm_person_tag_sources")
    assert stored == [[f"person:{vera}", vera, None, "manual"]] * 2
    # The card, the list and its tag filter see them.
    assert _card_tags(vera) == {("custom", "vip", "manual"), ("pain", "продажи", "manual")}
    assert _listed("custom:vip") == {vera}
    # A repeat is a no-op, a remove removes, both journalled once.
    assert _tags(vera, body).json()["added"] == []
    r = _tags(vera, {"remove": [{"kind": "custom", "tag": "vip"}]})
    assert [t["tag"] for t in r.json()["removed"]] == ["vip"]
    assert _card_tags(vera) == {("pain", "продажи", "manual")}
    assert _listed("custom:vip") == set()
    kinds = _q(pg, "select json_agg(kind order by id) from crm_events "
                   f"where person_id = '{vera}'")
    assert kinds == ["tag_added", "tag_added", "tag_removed"]
    # The legacy table (Telegram-keyed) is untouched.
    assert pg.value("select count(*) from crm_lead_tags") == "0"


def test_tg_person_still_writes_the_legacy_table(people: dict[str, str],
                                                 pg: PgCluster) -> None:
    """A person with Telegram keeps the path."""
    anna = people["anna"]
    r = _tags(anna, {"add": [{"kind": "custom", "tag": "vip"}]})
    assert r.status_code == 200, r.text
    assert {(t["tg_id"], t["tag"]) for t in r.json()["tags"]} == {(fx.TG_ANNA, "vip")}
    assert _legacy_set(pg) == _mirror_set(pg) and len(_legacy_set(pg)) == 1
    assert pg.value("select count(*) from crm_person_tag_sources "
                    "where source_key like 'person:%'") == "0"


# ── the mirror, the backfill, the set check ─────────────────────────────────

def test_mirror_follows_every_legacy_write(people: dict[str, str], pg: PgCluster) -> None:
    _legacy_auto(pg, fx.TG_ANNA, ["pain", "source"], [("pain", "продажи"), ("source", "webinar")])
    assert _legacy_set(pg) == _mirror_set(pg) and len(_mirror_set(pg)) == 2
    _legacy_auto(pg, fx.TG_ANNA, ["source"], [])
    _legacy_auto(pg, fx.TG_BORIS, ["temp"], [("temp", "тёплый")])
    assert _legacy_set(pg) == _mirror_set(pg) and len(_mirror_set(pg)) == 2
    _legacy_manual(pg, fx.TG_ANNA, "pain", "продажи")  # auto → manual
    _legacy_manual(pg, fx.TG_GLEB, "custom", "vip")
    assert _legacy_set(pg) == _mirror_set(pg) and len(_mirror_set(pg)) == 3
    _legacy_manual(pg, fx.TG_BORIS, "temp", "тёплый", "remove")
    assert _legacy_set(pg) == _mirror_set(pg) and len(_mirror_set(pg)) == 2
    assert _q(pg, "select crm_person_tags_check()") == {
        "legacy": 2, "mirror": 2, "missing": 0, "extra": 0, "mismatch": 0}


def test_backfill_is_repeatable_and_closes_every_drift(people: dict[str, str],
                                                       pg: PgCluster) -> None:
    _legacy_auto(pg, fx.TG_ANNA, ["pain"], [("pain", "продажи"), ("pain", "время")])
    _legacy_manual(pg, fx.TG_BORIS, "custom", "vip")
    # Drift made past the trigger (replica role): a missing row, an extra row, a
    # changed origin.
    pg.sql("set session_replication_role = replica; "
           "insert into crm_lead_tags (tg_id, kind, tag, origin, set_by) "
           f"values ({fx.TG_GLEB}, 'temp', 'hot', 'auto', 'enricher'); "
           f"delete from crm_lead_tags where tg_id = {fx.TG_BORIS}; "
           "update crm_lead_tags set origin = 'manual', set_by = 'owner:1' "
           "where tag = 'время'; set session_replication_role = origin;")
    assert _q(pg, "select crm_person_tags_check()") == {
        "legacy": 3, "mirror": 3, "missing": 1, "extra": 1, "mismatch": 1}
    assert _q(pg, "select crm_person_tags_backfill()") == {
        "inserted": 1, "updated": 1, "deleted": 1}
    assert _q(pg, "select crm_person_tags_backfill()") == {
        "inserted": 0, "updated": 0, "deleted": 0}
    assert _legacy_set(pg) == _mirror_set(pg)
    assert _q(pg, "select crm_person_tags_check()") == {
        "legacy": 3, "mirror": 3, "missing": 0, "extra": 0, "mismatch": 0}


def test_backfill_never_touches_person_tags(people: dict[str, str], pg: PgCluster) -> None:
    assert _tags(people["vera"], {"add": [{"kind": "custom", "tag": "vip"}]}).status_code == 200
    assert _q(pg, "select crm_person_tags_backfill()") == {
        "inserted": 0, "updated": 0, "deleted": 0}
    assert pg.value("select count(*) from crm_person_tag_sources") == "1"


def test_crm_reads_the_person_native_store(people: dict[str, str], pg: PgCluster) -> None:
    """The CRM card shows the store's contributions, not the legacy rows."""
    _legacy_manual(pg, fx.TG_ANNA, "custom", "vip")
    pg.sql("set session_replication_role = replica; delete from crm_lead_tags; "
           "set session_replication_role = origin;")
    assert _card_tags(people["anna"]) == {("custom", "vip", "manual")}


def test_store_refuses_contact_data_and_direct_writes(people: dict[str, str],
                                                      pg: PgCluster) -> None:
    vera = people["vera"]
    r = pg.sql("insert into crm_person_tag_sources (source_key, person_id, kind, tag, origin, "
               f"set_by) values ('person:{vera}', '{vera}', 'custom', 'a@b.example', "
               "'manual', 'x')", check=False)
    assert r.returncode != 0 and "crm_person_tag_sources_tag_check" in r.stderr
    r = pg.sql("insert into crm_person_tag_sources (source_key, person_id, kind, tag, origin, "
               f"set_by) values ('person:{uuid.uuid4()}', '{vera}', 'custom', 'x', "
               "'manual', 'x')", check=False)
    assert r.returncode != 0 and "crm_person_tag_sources_key_check" in r.stderr


# ── merge / unmerge ─────────────────────────────────────────────────────────

def test_merge_unions_the_tags_and_unmerge_gives_them_back(people: dict[str, str],
                                                           pg: PgCluster) -> None:
    anna, vera = people["anna"], people["vera"]
    _legacy_auto(pg, fx.TG_ANNA, ["pain"], [("pain", "продажи")])
    assert _tags(vera, {"add": [{"kind": "pain", "tag": "продажи"},
                                {"kind": "custom", "tag": "почта"}]}).status_code == 200
    merge_id = _q(pg, f"select crm_person_merge('{anna}', '{vera}', 'test', 'tester')")
    # «manual wins»: Vera's manual contribution beats Anna's auto one.
    union = {("pain", "продажи", "manual"), ("custom", "почта", "manual")}
    assert _card_tags(anna) == union
    assert _card_tags(vera) == union  # the loser's id opens the root
    assert _listed("custom:почта") == {anna}
    # The contributions themselves did not move or change.
    assert pg.value("select count(*) from crm_person_tag_sources "
                    f"where person_id = '{vera}'") == "2"
    out = merge_id["merge_id"] if isinstance(merge_id, dict) else merge_id
    pg.sql(f"select crm_person_unmerge({int(out)}, 'tester')")
    assert _card_tags(anna) == {("pain", "продажи", "auto")}
    assert _card_tags(vera) == {("pain", "продажи", "manual"), ("custom", "почта", "manual")}
    assert _listed("custom:почта") == {vera}


def test_remove_on_the_root_removes_a_merged_persons_tag(people: dict[str, str],
                                                         pg: PgCluster) -> None:
    anna, vera = people["anna"], people["vera"]
    assert _tags(vera, {"add": [{"kind": "custom", "tag": "почта"}]}).status_code == 200
    pg.sql(f"select crm_person_merge('{anna}', '{vera}', 'test', 'tester')")
    r = _tags(anna, {"remove": [{"kind": "custom", "tag": "почта"}]})
    assert r.status_code == 200 and [t["tag"] for t in r.json()["removed"]] == ["почта"]
    assert _card_tags(anna) == set()
    assert pg.value("select count(*) from crm_person_tag_sources") == "0"




def _tag_sets(answers: dict[str, bytes]) -> dict[str, Any]:
    """Per legacy answer: the set of (row key, kind, tag, origin) it shows."""
    out: dict[str, Any] = {}
    for name, raw in answers.items():
        body = json.loads(raw)
        rows = body["items"] if isinstance(body.get("items"), list) else [body]
        out[name] = {(str(r.get("application_id") or r.get("tg_id") or "card"),
                      t.get("kind"), t.get("tag"), t.get("origin"))
                     for r in rows for t in (r.get("tags") or [])}
        facets = body.get("facets") if isinstance(body.get("facets"), dict) else {}
        out[name + ":facets"] = {(f.get("kind"), f.get("tag"), f.get("count"))
                                 for f in facets.get("tags") or []}
    return out


_TAG_SOURCE_ROWS = ("select count(*) from crm_source_rows() "
                    "where source_table = 'crm_lead_tags'")


def test_store_read_failure_degrades_like_the_legacy_read(
        people: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The store unreadable: the card answers without tags, it and the list say
    ``tags_unavailable`` and a tag filter is 503 (as the read before)."""
    async def down(tg_ids: Any, roots: Any) -> list[dict[str, Any]]:
        raise httpx.ConnectError("down")

    card = f"{_BASE}/persons/{people['anna']}"
    assert client.get(card, headers=_h(None)).json()["tags_unavailable"] is False
    monkeypatch.setattr(db, "crm_person_tags_of", down)
    broken = client.get(card, headers=_h(None))
    assert (broken.status_code, broken.json()["tags"], broken.json()["tags_unavailable"]) == (200, [], True)
    crm_api._SNAPSHOT_CACHE.clear()
    r = client.get(f"{_BASE}/persons", headers=_h(None))
    assert r.status_code == 200 and r.json()["tags_unavailable"] is True
    r = client.get(f"{_BASE}/persons", params={"tag": "vip"}, headers=_h(None))
    assert r.status_code == 503 and r.json()["error"]["code"] == "CRM_UNAVAILABLE"


# ── ──────────────────────────────────────

def _item_tags(pid: str, tag: str) -> set[tuple[str, str, str]]:
    crm_api._SNAPSHOT_CACHE.clear()
    r = client.get(f"{_BASE}/persons", params={"tag": tag}, headers=_h(None))
    assert r.status_code == 200, r.text
    item = next(i for i in r.json()["items"] if i["person_id"] == pid)
    return {(t["kind"], t["tag"], t["origin"]) for t in item["tags"]}


def test_flag_off_keeps_the_first_tg_origin(people: dict[str, str], pg: PgCluster,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Without CRM_WRITE the card and the list aggregate as before F5 –
    the first tg id's chip wins; «manual wins» only with the flag."""
    anna, boris = people["anna"], people["boris"]
    pg.sql(f"select crm_person_merge('{anna}', '{boris}', 'test', 'tester')")
    _legacy_auto(pg, fx.TG_ANNA, ["pain"], [("pain", "продажи")])  # the first tg: auto
    _legacy_manual(pg, fx.TG_BORIS, "pain", "продажи")  # the second tg: manual
    monkeypatch.setattr(settings, "crm_write", False)
    assert _card_tags(anna) == {("pain", "продажи", "auto")}
    assert _item_tags(anna, "pain:продажи") == {("pain", "продажи", "auto")}
    monkeypatch.setattr(settings, "crm_write", True)
    assert _card_tags(anna) == {("pain", "продажи", "manual")}
    assert _item_tags(anna, "pain:продажи") == {("pain", "продажи", "manual")}


_TG_TAG_ONLY = 7999


def _tg_owner(pg: PgCluster, tg: int) -> str:
    return pg.value("select coalesce(crm_person_root(person_id)::text, '') from "
                    f"crm_person_owners where kind = 'tg_id' and value = '{tg}'")


def test_tag_only_tg_is_resolved_into_a_person(people: dict[str, str], pg: PgCluster) -> None:
    """A tg the enricher tagged without any other source row
    gets a person through the linker (observation ``tag_tg``, rule ``row_tg``);
    a full reconciliation keeps it; a tg someone already owns gets no new person."""
    n_people = pg.value("select count(*) from crm_people")
    _legacy_auto(pg, _TG_TAG_ONLY, ["pain"], [("pain", "продажи")])
    _legacy_auto(pg, fx.TG_ANNA, ["source"], [("source", "webinar")])
    pg.sql("select crm_link_batch(1000, false)")  # the incremental pass
    pid = _tg_owner(pg, _TG_TAG_ONLY)
    assert pid, "a tag-only tg must get an owner"
    assert int(pg.value("select count(*) from crm_people")) == int(n_people) + 1
    assert _tg_owner(pg, fx.TG_ANNA) == people["anna"]
    link = _q(pg, "select json_agg(json_build_array(source_id, rule, "
                  "crm_person_root(person_id)) order by source_id) from crm_person_links "
                  "where source_table = 'crm_lead_tags'")
    assert link == [[str(fx.TG_ANNA), "row_tg", people["anna"]],
                    [str(_TG_TAG_ONLY), "row_tg", pid]]
    obs = _q(pg, "select json_agg(distinct evidence) from crm_person_identities "
                 "where source_table = 'crm_lead_tags' and retracted_at is null")
    assert obs == ["tag_tg"]
    assert _card_tags(pid) == {("pain", "продажи", "auto")}
    # Full reconciliation: the owner and the person stay.
    for _ in range(2):
        out = _q(pg, "select crm_link_batch(1000, true)")
        assert out["owners_gone"] == 0 and out["gone"] == 0, out
        assert _tg_owner(pg, _TG_TAG_ONLY) == pid
    # The last tag gone: the next full pass drops the row and the ownership.
    _legacy_manual(pg, _TG_TAG_ONLY, "pain", "продажи", "remove")
    out = _q(pg, "select crm_link_batch(1000, true)")
    assert out["gone"] == 1 and out["owners_gone"] == 1, out
    assert _tg_owner(pg, _TG_TAG_ONLY) == ""


def test_tag_only_person_exists_with_the_write_flag_off(
        people: dict[str, str], pg: PgCluster, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deliberate: the linker's tag source does not look at
    CRM_WRITE – with the flag off a tag-only tg is still a person (crm_people,
    ownership, the /crm/v1/persons/{id} card). It is NOT in
    the /crm/v1/persons list (built from applications), flag on or off. Deliberate behaviour for the release note, not an accident."""
    monkeypatch.setattr(settings, "crm_write", False)
    monkeypatch.setattr(settings, "crm_person_reads", True)
    n_people = int(pg.value("select count(*) from crm_people"))
    _legacy_auto(pg, _TG_TAG_ONLY, ["pain"], [("pain", "продажи")])
    pg.sql("select crm_link_batch(1000, false)")
    pid = _tg_owner(pg, _TG_TAG_ONLY)
    assert pid, "the linker made a person of the tag-only tg"
    assert int(pg.value("select count(*) from crm_people")) == n_people + 1
    assert _card_tags(pid) == {("pain", "продажи", "auto")}
    crm_api._SNAPSHOT_CACHE.clear()
    listed = client.get(f"{_BASE}/persons", headers=_h(None))
    assert listed.status_code == 200, listed.text
    assert pid not in {i["person_id"] for i in listed.json()["items"]}


def _merge(pg: PgCluster, winner: str, loser: str) -> int:
    out = _q(pg, f"select crm_person_merge('{winner}', '{loser}', 'test', 'tester')")
    assert out["status"] == "merged", out
    return int(out["merge_id"])


def _unmerge(pg: PgCluster, merge_id: int) -> dict[str, Any]:
    out = _q(pg, f"select crm_person_unmerge({merge_id}, 'tester')")
    assert isinstance(out, dict)
    return out


def test_unmerge_refuses_after_a_moved_tg_contribution_changed(people: dict[str, str],
                                                               pg: PgCluster) -> None:
    """(): the journal carries the loser's tag
    contributions; an enricher re-asserting the same auto tag is no edit, but
    the loser's auto turned manual through the merged root refuses the unmerge."""
    anna, boris = people["anna"], people["boris"]
    _legacy_auto(pg, fx.TG_BORIS, ["pain"], [("pain", "продажи")])
    m = _merge(pg, anna, boris)
    snap = _q(pg, f"select before_loser -> 'tags' from crm_person_merges where id = {m}")
    assert [(t["source_key"], t["kind"], t["tag"], t["origin"]) for t in snap] == [
        (f"tg:{fx.TG_BORIS}", "pain", "продажи", "auto")]
    _legacy_auto(pg, fx.TG_BORIS, ["pain"], [("pain", "продажи")])  # refresh only
    assert _unmerge(pg, m)["status"] == "undone"
    m = _merge(pg, anna, boris)
    # The CRM tag on the merged root: Boris's auto contribution turns manual.
    assert _tags(anna, {"add": [{"kind": "pain", "tag": "продажи"}]}).status_code == 200
    out = _unmerge(pg, m)
    assert out["status"] == "refused", out
    assert {"code": "tag_changed", "source_key": f"tg:{fx.TG_BORIS}", "kind": "pain",
            "tag": "продажи"} in out["reasons"]
    # Nothing moved back.
    assert _tg_owner(pg, fx.TG_BORIS) == anna


def test_unmerge_refuses_after_a_moved_person_contribution_was_deleted(
        people: dict[str, str], pg: PgCluster) -> None:
    """A remove on the root deleted the loser's direct tag → refused."""
    anna, vera = people["anna"], people["vera"]
    assert _tags(vera, {"add": [{"kind": "custom", "tag": "почта"}]}).status_code == 200
    m = _merge(pg, anna, vera)
    assert _tags(anna, {"remove": [{"kind": "custom", "tag": "почта"}]}).status_code == 200
    out = _unmerge(pg, m)
    assert out["status"] == "refused", out
    assert out["reasons"] == [{"code": "tag_changed", "source_key": f"person:{vera}",
                               "kind": "custom", "tag": "почта"}]
    assert pg.value(f"select merged_into from crm_people where id = '{vera}'") == anna


def _legacy_tags(pg: PgCluster, tg: int) -> set[tuple[str, str]]:
    rows = _q(pg, "select coalesce(json_agg(json_build_array(kind, tag)), '[]') "
                  f"from crm_lead_tags where tg_id = {tg}")
    return {(k, t) for k, t in rows}


def _legacy_rows(pg: PgCluster, tg: int) -> str:
    """Every column of the tg's legacy rows (byte comparison)."""
    return pg.value("select coalesce(json_agg(t order by kind, tag), '[]') "
                    f"from crm_lead_tags t where tg_id = {tg}")


_CTX = '{"actor": "alpha", "actor_kind": "agent"}'
_WAITING = "select count(*) from pg_locks where locktype = 'advisory' and not granted"


def _wait_until(cond: Any, timeout: float = 5.0) -> bool:
    import time as _time

    end = _time.monotonic() + timeout
    while _time.monotonic() < end:
        if cond():
            return True
        _time.sleep(0.02)
    return False


def test_tag_remove_holds_the_people_mutex_across_root_and_closure(
        people: dict[str, str], pg: PgCluster) -> None:
    """crm_update_tags takes the people mutex BEFORE it
    resolves the root and the closure and keeps it to the commit. Coordinated:
    the remove on the merged root is parked after its closure capture (a held
    per-tg lock); an unmerge of the loser plus a direct tag on it must wait
    for the remove – never run in between and lose that tag to the stale closure."""
    import threading

    anna, vera = people["anna"], people["vera"]
    _legacy_manual(pg, fx.TG_ANNA, "custom", "x")
    m = _merge(pg, anna, vera)
    # A session holding Anna's per-tg lock until we say commit.
    hold = _session(pg)
    assert hold.stdin is not None
    hold.stdin.write("begin; select pg_advisory_xact_lock(hashtextextended("
                     f"'crm_lead_tags:{fx.TG_ANNA}', 0));\n")
    hold.stdin.flush()
    results: dict[str, Any] = {}
    try:
        assert _wait_until(lambda: pg.value(
            "select count(*) from pg_locks where locktype = 'advisory' and granted") != "0")
        remove = threading.Thread(target=lambda: results.__setitem__("remove", pg.sql(
            f"select crm_update_tags('{anna}', '[{fx.TG_ANNA}]', "
            "'{\"remove\": [{\"kind\": \"custom\", \"tag\": \"x\"}]}', "
            f"'{_CTX}')", check=False)))
        remove.start()
        assert _wait_until(lambda: pg.value(_WAITING) == "1")  # parked on the tg lock

        def other() -> None:
            results["unmerge"] = pg.sql(f"select crm_person_unmerge({m}, 'tester')",
                                        check=False)
            results["add"] = pg.sql(
                f"select crm_update_tags('{vera}', '[]', "
                "'{\"add\": [{\"kind\": \"custom\", \"tag\": \"x\"}]}', "
                f"'{_CTX}')", check=False)

        racer = threading.Thread(target=other)
        racer.start()
        # The unmerge waits for the people mutex (fixed) or runs through (bug).
        _wait_until(lambda: pg.value(_WAITING) == "2" or not racer.is_alive(), 1.0)
    finally:
        hold.stdin.write("commit;\n")
        hold.stdin.close()
        hold.wait(10)
    remove.join(10)
    racer.join(10)
    assert results["remove"].returncode == 0, results["remove"].stderr
    assert results["unmerge"].returncode == 0, results["unmerge"].stderr
    assert json.loads(results["unmerge"].stdout)["status"] == "undone"
    assert results["add"].returncode == 0, results["add"].stderr
    # Anna's tag is removed; Vera – independent again – keeps the tag put on her.
    assert pg.value("select count(*) from crm_lead_tags") == "0"
    assert _q(pg, "select json_agg(source_key) from crm_person_tag_sources") == [
        f"person:{vera}"]


def test_stale_caller_tg_ids_never_reach_an_unmerged_loser(people: dict[str, str],
                                                           pg: PgCluster) -> None:
    """The TG set comes from the ownership under the people mutex,
    never from the caller. Staged deterministically: the caller resolves the
    winner's TG ids (Anna's and Boris's) -> Boris is unmerged in another
    connection -> the tag call on the winner arrives with that stale list. Boris
    is independent again: neither a remove nor an add may touch his tag."""
    anna, boris = people["anna"], people["boris"]
    _legacy_manual(pg, fx.TG_ANNA, "custom", "x")
    _legacy_manual(pg, fx.TG_BORIS, "custom", "x")
    m = _merge(pg, anna, boris)
    stale = _q(pg, f"select crm_people_tg_ids('[\"{anna}\"]') -> '{anna}' -> 'tg_ids'")
    assert stale == sorted([fx.TG_ANNA, fx.TG_BORIS]), stale
    boris_before = _legacy_rows(pg, fx.TG_BORIS)
    assert _unmerge(pg, m)["status"] == "undone"
    stale_json = json.dumps(stale)
    removed = _q(pg, f"select crm_update_tags('{anna}', '{stale_json}', "
                     "'{\"remove\": [{\"kind\": \"custom\", \"tag\": \"x\"}]}', "
                     f"'{_CTX}')")
    assert removed["http"] == 200, removed
    assert _legacy_tags(pg, fx.TG_ANNA) == set()
    assert _legacy_tags(pg, fx.TG_BORIS) == {("custom", "x")}, "the loser's tag was removed"
    added = _q(pg, f"select crm_update_tags('{anna}', '{stale_json}', "
                   "'{\"add\": [{\"kind\": \"custom\", \"tag\": \"y\"}]}', "
                   f"'{_CTX}')")
    assert added["http"] == 200, added
    assert _legacy_tags(pg, fx.TG_ANNA) == {("custom", "y")}
    assert _legacy_tags(pg, fx.TG_BORIS) == {("custom", "x")}, "the loser got a tag"
    assert _legacy_rows(pg, fx.TG_BORIS) == boris_before


def test_tag_add_ignores_a_missing_caller_tg_list(people: dict[str, str],
                                                  pg: PgCluster) -> None:
    """The caller's list is not needed at all – an empty one still tags every
    TG the person owns (the route sends none)."""
    anna = people["anna"]
    out = _q(pg, f"select crm_update_tags('{anna}', '[]', "
                 "'{\"add\": [{\"kind\": \"custom\", \"tag\": \"z\"}]}', "
                 f"'{_CTX}')")
    assert out["http"] == 200, out
    assert _legacy_tags(pg, fx.TG_ANNA) == {("custom", "z")}


_LEGACY_RULE = ("alter table crm_lead_tags drop constraint crm_lead_tags_tag_check; "
                "alter table crm_lead_tags add constraint crm_lead_tags_tag_check "
                "check ({})")


def test_mirror_follows_a_looser_legacy_tag_rule(people: dict[str, str], pg: PgCluster) -> None:
    """The store's tag rule applies to 'person:' rows only; a 'tg:' row is a
    1:1 copy of a legacy row, which already checked – a re-applied with
    a looser rule (here: up to 60 chars) never makes the trigger fail a legacy write."""
    long_tag = "a" * 60
    pg.sql(_LEGACY_RULE.format("char_length(tag) between 1 and 60"))
    try:
        r = pg.sql(f"select crm_lead_tag_manual({fx.TG_ANNA}, 'custom', '{long_tag}', "
                   "'add', 'owner:1')", check=False)
        assert r.returncode == 0, r.stderr
        assert _legacy_set(pg) == _mirror_set(pg) and len(_mirror_set(pg)) == 1
        # A person's own tag still follows the strict rule.
        vera = people["vera"]
        r = pg.sql("insert into crm_person_tag_sources (source_key, person_id, kind, tag, "
                   f"origin, set_by) values ('person:{vera}', '{vera}', 'custom', "
                   f"'{long_tag}', 'manual', 'x')", check=False)
        assert r.returncode != 0 and "crm_person_tag_sources_tag_check" in r.stderr
    finally:
        pg.sql("set session_replication_role = replica; delete from crm_lead_tags; "
               "delete from crm_person_tag_sources; set session_replication_role = origin; "
               + _LEGACY_RULE.format("char_length(tag) between 1 and 48 and tag = btrim(tag) "
                                     "and public.crm_lead_tag_ok(tag)"))


def _session(pg: PgCluster) -> Any:
    """A psql session fed line by line (an open transaction across steps)."""
    import subprocess

    return subprocess.Popen(
        [str(PG_BIN / "psql"), "-h", str(pg.socket_dir), "-U", "postgres", "-d", pg.db,
         "-qAt", "-v", "ON_ERROR_STOP=1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=pg.env)


def test_two_backfills_at_once_serialise(people: dict[str, str], pg: PgCluster) -> None:
    """The backfill locks the legacy table SHARE ROW EXCLUSIVE (self-
    conflicting): a second run waits for the first and finds nothing to do,
    instead of racing it into a unique violation."""
    import threading

    pg.sql("set session_replication_role = replica; "
           "insert into crm_lead_tags (tg_id, kind, tag, origin, set_by) "
           f"values ({fx.TG_GLEB}, 'temp', 'hot', 'auto', 'enricher'); "
           "set session_replication_role = origin;")
    first = _session(pg)
    assert first.stdin is not None and first.stdout is not None
    first.stdin.write("begin; select crm_person_tags_backfill();\n")
    first.stdin.flush()
    assert json.loads(first.stdout.readline()) == {"inserted": 1, "updated": 0, "deleted": 0}
    out: dict[str, Any] = {}
    second = threading.Thread(target=lambda: out.__setitem__(
        "r", pg.sql("select crm_person_tags_backfill()", check=False)))
    second.start()
    try:
        assert _wait_until(lambda: pg.value(
            "select count(*) from pg_locks where not granted") != "0")
    finally:
        first.stdin.write("commit;\n")
        first.stdin.close()
        first.wait(10)
    second.join(10)
    assert out["r"].returncode == 0, out["r"].stderr
    assert json.loads(out["r"].stdout) == {"inserted": 0, "updated": 0, "deleted": 0}




@pytest.mark.parametrize("tag, allowed", [
    ("webinar_20261009", True), ("webinar_2026-10-09", True),
    ("webinar_20261399", False), ("webinar_2026-1009", False), ("event_20261009", False),
])
def test_only_a_webinar_date_tag_may_carry_more_than_six_digits(
        pg: PgCluster, tag: str, allowed: bool) -> None:
    """The API and the table check agree on the one exception to the digit rule."""
    assert pg.value(f"select public.crm_lead_tag_ok('{tag}')") == ("t" if allowed else "f")
    if allowed:
        assert normalize_tag(tag) == tag
    else:
        with pytest.raises(ValueError, match="contact data"):
            normalize_tag(tag)
