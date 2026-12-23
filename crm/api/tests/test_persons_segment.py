"""GET /persons ``segment`` filter (webinar | main) and its facet. The real routers and ``app.db``
over the real ``app.pgrest`` on a throwaway PostgreSQL.

A segment selects people by their EVENTS, not by ``lead_channel``:

  * webinar – a webinar registration (merged people counted once);
  * main – an application, a main-stream order, or a main-stream payment-journal event
    (link issued / payment received); a buyer of the add-on only is NOT in it.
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

from app import crm_api, crm_keys, db
from app.config import settings
from app.errors import register_error_handlers
from tests import crm_fixtures as fx
from tests.pgrest_harness import PgCluster, PgRestStub

app = FastAPI()
register_error_handlers(app)
app.include_router(crm_api.router)
client = TestClient(app, raise_server_exceptions=False)

_BASE = "/crm/v1"
_READER = "crmkey_test_segment_reader_secret"
_DAY = "2026-10-{:02d}T10:00:00+00:00"
# The cast: key → (kind of rows). Ids are derived (fx.parity_id) per key number.
_N = {"web": 1, "app": 2, "both": 3, "none": 4, "addon": 5, "legacy": 6, "ord3": 7, "m_reg": 8,
      "m_app": 9, "mj_root": 10, "mj_child": 11, "jl": 12, "jt": 13, "jo": 14, "jrcv": 15,
      "jrt": 16, "jro": 17, "jx": 18, "jn": 19, "jg": 20, "jv": 21, "jk": 22,
      "jxo": 23, "jvo": 24, "vip": 25}
TEAM_TG = 777000111  # a team account of the tests; settings only know it in the team test
LINK_ADDON = "11111111-1111-4111-8111-111111111111"
LINK_GONE = "33333333-3333-4333-8333-333333333333"
LINK_NEW = "22222222-2222-4222-8222-222222222222"


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "crm_api", True)
    monkeypatch.setattr(settings, "crm_write", False)
    monkeypatch.setattr(settings, "crm_keys", f"reader:{_sha(_READER)}:crm:read")
    monkeypatch.setattr(settings, "founder_tg_id", fx.FOUNDER)
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", "", raising=False)
    monkeypatch.setenv("PUBLIC_RL_ENABLED", "false")
    crm_api._LEADS_CACHE.clear()
    crm_api._SNAPSHOT_CACHE.clear()
    crm_keys._LOOKUP_CACHE.clear()


def _email(key: str) -> str:
    return f"{key}@segment.example"


def _order(n: int, *, stream: str, wave: str, status: str = "created",
           application: str | None = None, bind_tg: int | None = None,
           tier: str | None = None) -> tuple[str, str]:
    oid = fx.parity_id(n, "o")
    tier = tier or ("standard" if stream == "legacy" else "group")
    return oid, (
        "insert into crm_orders (id, stream, tier, wave, name, email, phone, "
        "amount_minor, client_idempotency_key, bind_tg, application_id, status, created_at) "
        f"values ('{oid}', '{stream}', '{tier}', '{wave}', 'Покупатель', "
        f"'{_email(f'o{n}')}', '', 222200, '{uuid.uuid4()}', "
        f"{'null' if bind_tg is None else bind_tg}, "
        f"{fx._lit(application)}, '{status}', '{_DAY.format(n)}');")  # noqa: SLF001


def _event(pg: PgCluster, person: str, kind: str, payload: dict[str, Any]) -> None:
    pg.sql("insert into crm_events (person_id, kind, actor, actor_kind, payload) values "
           f"('{person}', '{kind}', 'test', 'system', '{json.dumps(payload)}'::jsonb);")


@pytest.fixture(scope="module")
def cast(pg: PgCluster) -> dict[str, str]:
    """Seed the cast once; returns the root person id of each key."""
    sql: list[str] = []
    keys: dict[str, tuple[str, str]] = {}

    def reg(key: str, email: str | None = None) -> None:
        rid = fx.parity_id(_N[key], "r")
        sql.append(fx.reg_sql(rid, name=f"Участник {key}", email=email or _email(key),
                              tg=None, created=_DAY.format(_N[key])))
        keys.setdefault(key, ("crm_registrations", rid))

    def application(key: str, email: str | None = None) -> str:
        aid = fx.parity_id(_N[key], "a")
        sql.append(fx.app_sql(aid, name=f"Заявка {key}", email=email or _email(key), tg=None,
                              created=_DAY.format(_N[key])))
        keys.setdefault(key, ("crm_applications", aid))
        return aid

    def order(key: str, **kw: Any) -> None:
        oid, stmt = _order(_N[key], **kw)
        sql.append(stmt.replace(f"'{_email(f'o{_N[key]}')}'", f"'{_email(key)}'"))
        keys.setdefault(key, ("crm_orders", oid))

    reg("web")
    application("app")
    reg("both")
    application("both")
    sql.append("insert into crm_waitlist (id, name, email, source, created_at) values "
               f"('{fx.parity_id(_N['none'], 'a')}', 'Ожидание', '{_email('none')}', "
               f"'waiting', '{_DAY.format(_N['none'])}');")
    keys["none"] = ("crm_waitlist", fx.parity_id(_N["none"], "a"))
    order("addon", stream="main", wave="addon")
    order("vip", stream="main", wave="addon", tier="vip")
    order("legacy", stream="legacy", wave="early")
    order("ord3", stream="main", wave="early")
    reg("m_reg")
    application("m_app")
    sql.append("insert into crm_waitlist (id, name, email, source, created_at) values "
               f"('{fx.parity_id(_N['mj_root'], 'a')}', 'Корень', '{_email('mj_root')}', "
               f"'waiting', '{_DAY.format(_N['mj_root'])}');")
    keys["mj_root"] = ("crm_waitlist", fx.parity_id(_N["mj_root"], "a"))
    reg("mj_child")
    for key in ("jl", "jt", "jo", "jrcv", "jrt", "jro", "jx", "jn", "jg", "jv", "jk"):
        reg(key)
    # Orders the journal receipts of jx / jv point at (they are people of their own:
    # an order links to a person by its application or tg, not by e-mail). jxo is a add-on
    # order bound to a team account, so it drops out of the visible rows once the team is
    # configured; jvo is a visible main-stream main-sale order.
    order("jxo", stream="main", wave="addon", bind_tg=TEAM_TG)
    order("jvo", stream="main", wave="early")
    pg.sql("".join(sql))
    pg.sql(fx._LINKER_RESET)  # noqa: SLF001 - the linker is off until enabled
    pg.sql("select crm_link_batch(1000, true)")
    roots = {k: pg.value(f"select crm_person_root(person_id) from crm_person_links where "
                         f"source_table = '{t}' and source_id = '{i}'") for k, (t, i) in
             keys.items()}
    assert all(roots.values()) and len(set(roots.values())) == len(roots), roots
    # Merged people: a registration + a merged-in application (one person); and a
    # waitlist-only root with a merged-in child that holds a registration and a link.
    pg.sql(f"update crm_people set merged_into = '{roots['m_reg']}' "
           f"where id = '{roots['m_app']}'")
    pg.sql(f"update crm_people set merged_into = '{roots['mj_root']}' "
           f"where id = '{roots['mj_child']}'")
    # The journal: a CRM link (the main stream / its add-on offer / another product) and
    # received payments (a link nobody knows, the add-on link, a add-on order).
    _event(pg, roots["jl"], "payment_link_issued",
           {"product": "main", "wave": "early", "link_id": LINK_NEW})
    _event(pg, roots["jt"], "payment_link_issued",
           {"product": "main", "wave": "addon", "link_id": LINK_ADDON})
    _event(pg, roots["jo"], "payment_link_issued",
           {"product": "other", "wave": None, "link_id": "l-other"})
    _event(pg, roots["jrcv"], "payment_received",
           {"source": "link", "link_id": LINK_NEW})
    _event(pg, roots["jrt"], "payment_received",
           {"source": "link", "link_id": LINK_ADDON})
    _event(pg, roots["jro"], "payment_received",
           {"source": "order", "order_id": keys["addon"][1]})
    # No evidence of a main sale in these receipts.
    _event(pg, roots["jx"], "payment_received",
           {"source": "order", "order_id": fx.parity_id(_N["jxo"], "o"), "link_id": None})
    _event(pg, roots["jn"], "payment_received", {"source": "link"})
    _event(pg, roots["jg"], "payment_received",
           {"source": "link", "link_id": LINK_GONE})
    # Evidence: a visible main-stream order; an issued main link of another wave.
    _event(pg, roots["jv"], "payment_received",
           {"source": "order", "order_id": fx.parity_id(_N["jvo"], "o")})
    _event(pg, roots["jk"], "payment_received",
           {"source": "link", "link_id": LINK_NEW})
    _event(pg, roots["mj_child"], "payment_link_issued",
           {"product": "main", "wave": "second", "link_id": "l-child"})
    return roots


@pytest.fixture
def stub(pg: PgCluster, cast: dict[str, str],
         monkeypatch: pytest.MonkeyPatch) -> Iterator[PgRestStub]:
    with PgRestStub(pg) as s:
        monkeypatch.setattr(db.settings, "postgrest_url", s.url)
        yield s


def _h() -> dict[str, str]:
    return {"Authorization": f"Bearer {_READER}"}


def _list(**params: Any) -> dict[str, Any]:
    r = client.get(f"{_BASE}/persons", params={"limit": 100, **params}, headers=_h())
    assert r.status_code == 200, r.text
    return dict(r.json())


def _ids(**params: Any) -> set[str]:
    return {i["person_id"] for i in _list(**params)["items"]}


def _keys(cast: dict[str, str], ids: set[str]) -> set[str]:
    back = {v: k for k, v in cast.items()}
    return {back[i] for i in ids}


# The roots after the merges (m_app and mj_child are merged away).
WEBINAR = {"web", "both", "m_reg", "mj_root", "jl", "jt", "jo", "jrcv", "jrt", "jro",
               "jx", "jn", "jg", "jv", "jk"}
MAIN = {"app", "both", "ord3", "m_reg", "mj_root", "jl", "jrcv", "jv", "jk", "jvo"}


def test_segment_webinar_is_every_registrant_whatever_the_channel(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    out = _list(segment="webinar")
    got = _keys(cast, {i["person_id"] for i in out["items"]})
    # "both" applied AND registered: lead_channel shows the form only, yet it is in.
    assert got == WEBINAR
    assert out["total"] == len(WEBINAR)


def test_segment_main_is_applications_orders_and_main_payment_events(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    got = _keys(cast, _ids(segment="main"))
    # app-only, both, an main order, a merged-in application, a CRM link (also on a
    # merged-in id), a payment of an issued main-stream link, a payment of a main-stream order;
    # NOT: webinar-only, waitlist, another stream's order, add-on order, add-on link /
    # receipt, another product's link, a receipt with no order and no known link.
    assert got == MAIN
    for key in ("web", "none", "legacy", "addon", "jt", "jo", "jrt", "jro", "jx", "jn", "jg"):
        assert cast[key] not in _ids(segment="main"), key


def test_a_person_who_applied_and_registered_is_in_both_segments(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    assert cast["both"] in _ids(segment="webinar")
    assert cast["both"] in _ids(segment="main")
    neither = _ids()
    assert cast["none"] in neither and cast["none"] not in (
        _ids(segment="webinar") | _ids(segment="main"))


def test_a_add_on_only_buyer_is_listed_but_not_in_main(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    assert cast["addon"] in _ids()
    assert cast["addon"] not in _ids(segment="main")
    assert cast["addon"] not in _ids(segment="webinar")


def test_a_vip_only_buyer_is_listed_but_not_in_main(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    """a vip order is a add-on offer order (wave 'addon')."""
    assert cast["vip"] in _ids()
    assert cast["vip"] not in _ids(segment="main")


def test_merged_people_are_one_row_and_events_of_either_id_count(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    web = [i["person_id"] for i in _list(segment="webinar")["items"]]
    main_ids = [i["person_id"] for i in _list(segment="main")["items"]]
    for ids in (web, main_ids):
        assert len(ids) == len(set(ids))
        assert cast["m_app"] not in ids and cast["mj_child"] not in ids  # merged away
    # root with the registration + the merged-in application: both segments
    assert cast["m_reg"] in web and cast["m_reg"] in main_ids
    # root whose merged child holds the registration and the journal link: both
    assert cast["mj_root"] in web and cast["mj_root"] in main_ids


def test_segment_combines_with_other_filters_as_and(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    # Registrants and applicants are at the stage «form»; a form-less order has none.
    stage = "form"
    in_stage = {i["person_id"] for i in _list()["items"] if i["stage"] == stage}
    main_ids = _ids(segment="main")
    want = main_ids & in_stage
    assert want and want != main_ids and in_stage - main_ids
    assert _ids(segment="main", stage=stage) == want
    assert _ids(segment="main", q="Заявка app") == {cast["app"]}
    assert _ids(segment="webinar", q="Заявка app") == set()


def test_segment_pages_stably_with_a_cursor(stub: PgRestStub, cast: dict[str, str]) -> None:
    full = [i["person_id"] for i in _list(segment="main")["items"]]
    assert len(full) == len(MAIN) > 2
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"segment": "main", "limit": 2}
        if cursor:
            params["cursor"] = cursor
        out = _list(**params)
        seen += [i["person_id"] for i in out["items"]]
        assert out["total"] == len(full)
        cursor = out["next_cursor"]
        if not out["has_more"]:
            break
    assert seen == full


@pytest.mark.parametrize("raw", [
    "bogus", "", "webinar,main", "Webinar", "the main stream"])
def test_unknown_segment_is_400_in_the_existing_error_shape(
        stub: PgRestStub, raw: str) -> None:
    r = client.get(f"{_BASE}/persons", params={"segment": raw}, headers=_h())
    base = client.get(f"{_BASE}/persons", params={"sort": "nope"}, headers=_h())
    assert r.status_code == 400 == base.status_code, r.text
    assert r.json()["error"]["code"] == base.json()["error"]["code"]
    # The rule of THIS parameter, not the «unsupported query parameter» of an unknown one.
    assert r.json()["error"]["message"].startswith("segment:"), r.text


def test_repeated_segment_is_400(stub: PgRestStub) -> None:
    for query in ("segment=webinar&segment=main", "segment=webinar&segment=webinar",
                  "&".join(["segment=webinar"] * 12)):
        r = client.get(f"{_BASE}/persons?{query}", headers=_h())
        assert r.status_code == 400 and r.json()["error"]["code"] == "VALIDATION_ERROR", r.text
        if query.count("&") < 5:  # past the framework's own list cap the wording is its own
            assert r.json()["error"]["message"].startswith("segment:"), r.text


def test_facets_count_the_segments_under_the_other_filters(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    out = _list()
    assert out["facets"]["segment"] == {"webinar": len(_ids(segment="webinar")),
                                        "main": len(_ids(segment="main"))}
    assert out["facets"]["segment"] == {"webinar": len(WEBINAR),
                                        "main": len(MAIN)}
    # Under another filter the counts follow it (as the stage / status facets).
    stage = "form"
    in_stage = _list(stage=stage)
    web = _ids(segment="webinar", stage=stage)
    main_ids = _ids(segment="main", stage=stage)
    assert in_stage["facets"]["segment"] == {"webinar": len(web), "main": len(main_ids)}
    assert len(main_ids) < len(_ids(segment="main"))  # the stage filter really narrowed it


def _segment_facet(**params: Any) -> dict[str, int]:
    return dict(_list(**params)["facets"]["segment"])


def test_segment_facet_is_the_same_whatever_the_segment_filter(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    # Fixture: webinar only (web), main only (app, ord3), both, neither (none).
    want = {"webinar": len(WEBINAR), "main": len(MAIN)}
    assert {"web", "app", "both", "none"} <= set(cast)
    assert _segment_facet() == want
    assert _segment_facet(segment="webinar") == want
    assert _segment_facet(segment="main") == want


def test_segment_facet_follows_the_other_filters_but_ignores_the_segment(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    stage = "form"
    web = len(_ids(segment="webinar", stage=stage))
    main_ids = len(_ids(segment="main", stage=stage))
    assert main_ids < len(MAIN)  # the stage filter really narrowed it
    want = {"webinar": web, "main": main_ids}
    for seg in (None, "webinar", "main"):
        params: dict[str, Any] = {"stage": stage}
        if seg:
            params["segment"] = seg
        assert _segment_facet(**params) == want, seg
    # q: only the applicant «app» (the main stream only) matches, whatever the segment.
    want_q = {"webinar": 0, "main": 1}
    for seg in (None, "webinar", "main"):
        params = {"q": "Заявка app"}
        if seg:
            params["segment"] = seg
        assert _segment_facet(**params) == want_q, seg


def test_other_facets_still_count_only_the_segments_people(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    for seg, keys in (("webinar", WEBINAR), ("main", MAIN)):
        out = _list(segment=seg)
        assert sum(out["facets"]["stage"].values()) == len(keys)
        assert sum(out["facets"]["status"].values()) == len(keys)
        want_stage: dict[str, int] = {}
        for i in out["items"]:
            want_stage[i["stage"] or "none"] = want_stage.get(i["stage"] or "none", 0) + 1
        assert out["facets"]["stage"] == want_stage
    whole = _list()["facets"]["stage"]
    assert whole != _list(segment="webinar")["facets"]["stage"]


def test_total_and_items_under_a_segment_are_unchanged(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    for seg, keys in (("webinar", WEBINAR), ("main", MAIN)):
        out = _list(segment=seg)
        assert out["total"] == len(keys)
        assert _keys(cast, {i["person_id"] for i in out["items"]}) == keys
    assert _list()["total"] == len(cast) - 2


def test_main_is_503_when_the_journal_is_unreadable_and_the_rest_still_serves(
        stub: PgRestStub, cast: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(db, "crm_payment_journal", down)
    r = client.get(f"{_BASE}/persons", params={"segment": "main"}, headers=_h())
    assert r.status_code == 503 and r.json()["error"]["code"] == "CRM_UNAVAILABLE"
    assert _keys(cast, _ids(segment="webinar")) >= {"web", "both"}
    # The list without a segment still answers (the facet then counts source rows only).
    assert len(_list()["items"]) == len(cast) - 2
    # No segment / webinar stays 200 and the main facet is counted from
    # the facts available (applications and orders; the journal-only people drop out).
    available = {"app", "both", "ord3", "m_reg", "jvo"}
    want = {"webinar": len(WEBINAR), "main": len(available)}
    assert _segment_facet() == want
    assert _segment_facet(segment="webinar") == want


def test_openapi_documents_the_segment_parameter(stub: PgRestStub) -> None:
    crm_api._OPENAPI_CACHE.clear()  # noqa: SLF001
    r = client.get(f"{_BASE}/openapi.json", headers=_h())
    assert r.status_code == 200, r.text
    op = r.json()["paths"]["/crm/v1/persons"]["get"]
    assert "segment" in {p["name"] for p in op["parameters"]}
    assert "webinar" in op["description"] and "main" in op["description"]


def test_add_on_receipt_of_an_order_out_of_view_does_not_make_main(
        stub: PgRestStub, cast: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    # The order is bound to a team account, so it is dropped from the visible rows;
    # its receipt (null link) is then no evidence of a main sale.
    monkeypatch.setattr(settings, "crm_team_tg_ids_raw", str(TEAM_TG), raising=False)
    crm_api._SNAPSHOT_CACHE.clear()
    main_ids = _list(segment="main", q="Участник jx")
    assert main_ids["total"] == 0 and main_ids["items"] == []
    assert main_ids["facets"]["segment"] == {"webinar": 1, "main": 0}
    web = _list(segment="webinar", q="Участник jx")
    assert [i["person_id"] for i in web["items"]] == [cast["jx"]]
    assert _list(q="Участник jx")["facets"]["segment"] == {"webinar": 1, "main": 0}


def test_receipt_with_neither_order_nor_link_is_not_main(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    assert cast["jn"] in _ids(segment="webinar")
    assert _list(segment="main", q="Участник jn")["total"] == 0


def test_receipt_of_a_link_the_journal_never_issued_is_not_main(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    assert cast["jg"] in _ids(segment="webinar")
    assert _list(segment="main", q="Участник jg")["total"] == 0


def test_receipt_of_a_main_order_or_an_issued_main_link_is_main(
        stub: PgRestStub, cast: dict[str, str]) -> None:
    got = _ids(segment="main")
    assert cast["jv"] in got and cast["jk"] in got
    # The rule itself, no other evidence in the way: order id present → only the order
    # decides; no order id → only a known issued link decides (None is never a key).
    order = {"main-main": {"stream": "main", "tier": "group", "wave": "early"},
             "main-addon": {"stream": "main", "tier": "group", "wave": "addon"}}
    issued = {"person_id": "p0", "kind": "payment_link_issued",
              "payload": {"product": "main", "wave": "early", "link_id": "L1"}}

    def hit(payload: dict[str, Any], *extra: dict[str, Any]) -> bool:
        ev = {"person_id": "p1", "kind": "payment_received", "payload": payload}
        return "p1" in crm_api._main_journal_roots(  # noqa: SLF001
            [*extra, ev], {k: dict(v) for k, v in order.items()}, lambda p: p)

    assert hit({"order_id": "main-main"})
    assert not hit({"order_id": "main-addon", "link_id": "L1"}, issued)
    assert not hit({"order_id": "gone", "link_id": "L1"}, issued)
    assert hit({"link_id": "L1"}, issued)
    assert not hit({"link_id": None})
    assert not hit({})
    assert not hit({"link_id": "L2"}, issued)
