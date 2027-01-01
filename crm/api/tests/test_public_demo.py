"""The public read-only demo (``CRM_PUBLIC_DEMO``): the real API process on a real database."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import itertools
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import httpx
import pytest

from tests.pgrest_harness import PgCluster, Server

CRM = Path(__file__).resolve().parents[2]
SEED = CRM / "db" / "seed-demo.sql"
SITE = CRM / "public-demo" / "site"
KEY = "crmkey_public_test_0000000000000000000000"  # not-a-secret: invented for the test
_BEARER = {"Authorization": f"Bearer {KEY}"}
_ADDRESSES = itertools.count(1)


def _expected() -> ModuleType:
    """The hand-written table of routes and rights (scripts/verify/expected.py)."""
    spec = importlib.util.spec_from_file_location("expected", CRM.parent / "scripts/verify/expected.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _visitor() -> dict[str, str]:
    """An address nobody else in this file has, as the reverse proxy reports it."""
    n = next(_ADDRESSES)
    return {"X-Forwarded-For": f"198.51.{n // 250}.{n % 250 + 1}"}


def _seed(database: PgCluster, zone: str = "UTC") -> None:
    database.run("psql", database.dsn, "-X", "-q", "-v", "ON_ERROR_STOP=1",
                 "-c", f"set timezone = '{zone}'", "-f", SEED)


def _copy(server: Server, source: PgCluster) -> PgCluster:
    name = f"crm_test_demo_{uuid.uuid4().hex[:12]}"
    server.create(name, source.db)
    return PgCluster(server, name)


@pytest.fixture(scope="module")
def seeded(server: Server) -> Iterator[PgCluster]:
    """A demo database nobody connects to: the tests copy it."""
    database = server.database()
    _seed(database)
    yield database
    database.close()


@contextlib.contextmanager
def _api(database: PgCluster, **env: str) -> Iterator[tuple[subprocess.Popen[str], str]]:
    """``uvicorn app.main:app`` with only the settings given; stops it afterwards."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    own = {k: v for k, v in os.environ.items() if not k.startswith("CRM_")}
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port),
         "--no-proxy-headers"],  # as in the container: only the API itself reads X-Forwarded-For
        cwd=CRM / "api", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**own, "CRM_DATABASE_URL": database.dsn, "CRM_UI_DIR": str(CRM / "ui"),
             "PYTHONDONTWRITEBYTECODE": "1", **env})
    try:
        yield process, f"http://127.0.0.1:{port}"
    finally:
        process.kill()
        process.communicate(timeout=30)


def _demo_env() -> dict[str, str]:
    return {"CRM_PUBLIC_DEMO": "true", "CRM_PUBLIC_DEMO_KEY": KEY,
            "CRM_PUBLIC_DEMO_URL": "https://demo.example", "CRM_PUBLIC_DEMO_DIR": str(SITE),
            "TRUSTED_PROXY_IPS": "127.0.0.1", "CRM_LINKER_ENABLED": "true"}


def _ready(process: subprocess.Popen[str], url: str) -> None:
    for _ in range(200):
        if process.poll() is not None:
            break
        with contextlib.suppress(httpx.TransportError):
            if httpx.get(f"{url}/health").status_code == 200:
                return
        time.sleep(0.1)
    process.kill()
    pytest.fail("the API did not start:\n" + process.communicate()[0][-3000:])


def _refused(process: subprocess.Popen[str], url: str) -> str:
    """The output of a start that has to fail: it never answers, and it ends."""
    for _ in range(300):
        if process.poll() is not None:
            assert process.returncode != 0
            return process.communicate()[0]
        with contextlib.suppress(httpx.TransportError):
            httpx.get(f"{url}/health")
            pytest.fail("the API started and answers")
        time.sleep(0.1)
    pytest.fail("the API neither started nor stopped")


@pytest.fixture(scope="module")
def demo(server: Server, seeded: PgCluster) -> Iterator[tuple[httpx.Client, PgCluster]]:
    """The running public demo and its database."""
    database = _copy(server, seeded)
    with _api(database, **_demo_env()) as (process, url):
        _ready(process, url)
        # The API logs every request: unread, a few thousand lines fill the pipe and stop it.
        assert process.stdout is not None
        drain = threading.Thread(target=process.stdout.read, daemon=True)
        drain.start()
        with httpx.Client(base_url=url) as web:
            yield web, database
        process.kill()
        drain.join(timeout=30)
    database.close()


# ── the API starts on the demo seed only ─────────────────────────────────────

@pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "America/Anchorage"])
def test_the_marker_is_a_fresh_seed_in_any_time_zone(server: Server, zone: str) -> None:
    from app import public_demo

    database = server.database()
    _seed(database, zone)
    found = public_demo.fingerprint(database.dsn)
    database.close()
    assert found == public_demo.SEED_FINGERPRINT, (
        "the seed or the schema changed: check the demo, then set SEED_FINGERPRINT in "
        f"app/public_demo.py to {found}")


@pytest.mark.parametrize("change", [
    "insert into crm_waitlist (id, name, email, goals, source) values "
    "(gen_random_uuid(), 'Ещё Один', 'one@more.example', 'x', 'waiting')",
    "update crm_dm_messages set text = 'настоящий текст' where chat_tg_id = 9000000001 and msg_id = 11",
    "update crm_applications set email = 'someone@real.example' where tg_id = 9000000002",
    "delete from crm_lead_tags where tg_id = 9000000008",
    "insert into crm_api_keys (name, key_sha256, scopes) values ('real', repeat('a', 64), '{crm:write}')",
    "create table my_clients (phone text)",
    "insert into crm_acq_touches (source_ref, kind, source, tg_id, occurred_at) "
    "select 'x' || n, 'bot_start', 'x', 100 + n, now() from generate_series(1, 300) n",
], ids=["a person more", "a text edited", "an e-mail edited", "a row removed", "a key added",
        "a table added", "a big table"])
def test_the_start_is_refused_on_anything_else(server: Server, seeded: PgCluster, change: str) -> None:
    database = _copy(server, seeded)
    database.sql(change)
    database.close()
    with _api(database, **_demo_env()) as (process, url):
        assert "the database is not the demo seed" in _refused(process, url)


def test_the_start_is_refused_on_an_empty_crm(server: Server) -> None:
    database = server.database()
    database.close()
    with _api(database, **_demo_env()) as (process, url):
        assert "the database is not the demo seed" in _refused(process, url)


@pytest.mark.parametrize("name, value", [
    ("CRM_KEYS", "me:" + "a" * 64 + ":crm:write"),
    ("CRM_UI_PASSWORD", "owner password"),
    ("CRM_UI_KEY", "crmkey_screen"),
    ("CRM_PUBLIC_DEMO_KEY", "crmkey_a_key_of_a_real_crm_by_mistake"),
    ("CRM_PUBLIC_DEMO_KEY", ""),
    ("CRM_PUBLIC_DEMO_URL", ""),
    ("CRM_PUBLIC_DEMO_DIR", ""),
])
def test_a_setup_that_is_not_a_demo_is_refused(seeded: PgCluster, name: str, value: str) -> None:
    with _api(seeded, **{**_demo_env(), name: value}) as (process, url):
        said = _refused(process, url)
    assert "CRM_PUBLIC_DEMO refused" in said and name in said
    assert not value or value not in said  # a refusal never prints a setting's value


def test_the_demo_is_off_unless_asked_for(server: Server, seeded: PgCluster) -> None:
    database = _copy(server, seeded)  # a normal API runs the linker: it changes its database
    with _api(database, CRM_UI_PASSWORD="p", CRM_UI_KEY="k") as (process, url):
        _ready(process, url)
        assert httpx.get(f"{url}/api/v1/session").json() == {"signed_in": False}
        assert httpx.get(f"{url}/api/v1/crm/persons").status_code == 401
        for method, path in _expected().PUBLIC_DEMO_ROUTES:
            assert httpx.request(method, url + path).status_code == 404, path
    database.close()


# ── what anybody can do with the running demo ────────────────────────────────

def test_the_screen_opens_without_a_password(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo
    assert web.get("/api/v1/session").json() == {"signed_in": True, "public_demo": True}
    people = web.get("/api/v1/crm/persons", headers=_visitor()).json()["data"]
    assert people["total"] == _expected().DEMO_PEOPLE
    assert web.post("/api/v1/session", json={"password": "any"}).status_code == 404
    assert web.post("/api/v1/crm/persons", json={}).status_code == 405
    assert KEY not in web.get("/ui/").text


def test_the_public_key_reads_and_does_nothing_else(demo: tuple[httpx.Client, PgCluster]) -> None:
    """Every route of the hand-written table, with the published key."""
    from app import public_demo

    web, database = demo
    expected = _expected()
    person = web.get("/crm/v1/persons", headers={**_BEARER, **_visitor()}).json()["items"][0]["person_id"]
    values = {"person_id": person, "name": "demo-agent", "key_name": "nothing", "chat_id": "-1009000000004",
              "path:path": "persons", "rest:path": "nothing-here"}
    seen = set()
    for method, path, opens in expected.ROUTES:
        if opens in (expected.PAGE, expected.SESSION, expected.SCREEN, expected.HEALTH):
            continue
        url = re.sub(r"\{([^}]+)\}", lambda found: values.get(found[1], "1"), path)
        body = {"tg_id": 9000000001} if path.endswith("persons:lookup") else {}
        answer = web.request(method, url, headers={**_BEARER, **_visitor(), "Idempotency-Key": str(uuid.uuid4())},
                             **({} if method in ("GET", "HEAD", "OPTIONS") else {"json": body}))
        where = f"{method} {path}: {answer.status_code} {answer.text[:200]}"
        reads = opens == expected.DETAILS or opens == expected.READ or (
            isinstance(opens, tuple) and expected.READ in opens)
        if opens == expected.NOWHERE or path.endswith("/payment-links"):
            assert answer.status_code == 404, where  # payment links are switched off in the demo
        elif reads:
            assert answer.status_code == 200, where
            seen.add("read")
        else:
            assert answer.status_code == 403 and answer.json()["error"]["code"] == "FORBIDDEN_SCOPE", where
            seen.add("refused")
    assert seen == {"read", "refused"}
    # Neither a read nor a refused write left a trace: the API would start on this database again.
    assert public_demo.fingerprint(database.dsn) == public_demo.SEED_FINGERPRINT


def test_the_database_itself_refuses_a_write(server: Server, seeded: PgCluster) -> None:
    """Even a key that may write (added by hand, past the start check) changes nothing."""
    database = _copy(server, seeded)
    other = "crmkey_test_written_by_hand"
    with _api(database, **_demo_env()) as (process, url):
        _ready(process, url)
        digest = hashlib.sha256(other.encode()).hexdigest()
        database.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
                     f"('hand', '{digest}', '{{crm:read,crm:write}}')")
        auth = {"Authorization": f"Bearer {other}"}
        person = httpx.get(f"{url}/crm/v1/persons", headers=auth).json()["items"][0]["person_id"]
        notes = database.value("select count(*) from crm_events")
        answer = httpx.post(f"{url}/crm/v1/persons/{person}/notes", json={"body": "x", "kind": "summary"},
                            headers={**auth, "Idempotency-Key": str(uuid.uuid4())})
    assert answer.status_code >= 400, answer.text
    assert database.value("select count(*) from crm_events") == notes
    database.close()


def test_one_visitor_cannot_use_up_the_limit_of_the_others(demo: tuple[httpx.Client, PgCluster]) -> None:
    """The key is one for everybody: 60 a minute are counted per address, the screen's reads too."""
    web, _ = demo
    # The proxy appends the real address: what the visitor wrote before it is not believed.
    greedy = [{**_BEARER, "X-Forwarded-For": f"10.0.0.{n % 200}, 203.0.113.7"} for n in range(61)]
    answers = [web.get("/crm/v1/model", headers=headers).status_code for headers in greedy]
    assert answers == [200] * 60 + [429]
    assert web.get("/api/v1/crm/model", headers={"X-Forwarded-For": "203.0.113.7"}).status_code == 429
    other = {"X-Forwarded-For": "203.0.113.8"}
    assert web.get("/crm/v1/model", headers={**_BEARER, **other}).status_code == 200
    assert web.get("/api/v1/crm/model", headers=other).status_code == 200


def test_an_ipv6_visitor_is_its_whole_network(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo

    def ask(address: str) -> int:
        return web.get("/crm/v1/model", headers={**_BEARER, "X-Forwarded-For": address}).status_code

    assert [ask(f"2001:db8:0:1::{n:x}") for n in range(1, 62)] == [200] * 60 + [429]
    assert ask("2001:db8:0:2::1") == 200


def test_a_flood_of_addresses_does_not_shut_out_a_new_visitor(demo: tuple[httpx.Client, PgCluster]) -> None:
    """The limiter keeps 5000 counters: when they are all taken the oldest goes, nobody is refused."""
    web, _ = demo
    for n in range(5001):
        web.get("/crm/v1/model", headers={"X-Forwarded-For": f"10.{n // 250}.{n % 250}.1"})
    newcomer = {**_BEARER, "X-Forwarded-For": "203.0.113.200"}
    assert web.get("/crm/v1/model", headers=newcomer).status_code == 200


# ── the page for agents ──────────────────────────────────────────────────────

def test_the_page_for_agents_says_the_same_in_three_forms(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo
    text, llms, page = web.get("/agent.md"), web.get("/llms.txt"), web.get("/agent/")
    assert text.text == llms.text and text.headers["content-type"].startswith("text/markdown")
    for answer in (text, page):
        assert KEY in answer.text and "https://demo.example" in answer.text
        assert not re.search(r"__[A-Z_]+__", answer.text)
    tools = re.findall(r'@server\.tool\(\s*name="([a-z_]+)"', (CRM / "mcp/crm_mcp/server.py").read_text())
    table = re.findall(r"^\| `([a-z_]+)` \|", text.text, re.M)
    assert sorted(table) == sorted(tools)  # a new tool gets a row here
    # The page's own script is the only one its policy runs.
    script = re.search(r"<script>(.*?)</script>", page.text, re.S)
    assert script
    digest = base64.b64encode(hashlib.sha256(script[1].encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in page.headers["content-security-policy"]


@pytest.mark.parametrize("path", ["/", "/ui/", "/agent/", "/agent.md", "/llms.txt", "/health",
                                  "/api/v1/session", "/nothing"])
def test_every_answer_forbids_sniffing_and_framing(demo: tuple[httpx.Client, PgCluster], path: str) -> None:
    headers = demo[0].get(path).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
