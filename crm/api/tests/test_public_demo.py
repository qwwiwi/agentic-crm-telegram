"""The public read-only demo (``CRM_PUBLIC_DEMO``): the real API process on a real database."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import itertools
import json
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
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import PoolTimeout

from tests.pgrest_harness import PG_BIN, PgCluster, Server

CRM = Path(__file__).resolve().parents[2]
SEED = CRM / "db" / "seed-demo.sql"
DEPLOY = CRM / "public-demo"
SITE = DEPLOY / "site"
API_ROLE, API_PASSWORD = "crm_demo_api", "only_for_this_test"  # not-a-secret: invented for the test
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


def _as_api(database: PgCluster) -> str:
    """The address the container of the API gets: the role that only reads."""
    return make_conninfo(database.dsn, user=API_ROLE, password=API_PASSWORD)


@pytest.fixture(scope="module")
def seeded(server: Server) -> Iterator[PgCluster]:
    """A demo database made by the init script of the container. Nobody connects to it: the
    tests copy it."""
    name = f"crm_test_demo_{uuid.uuid4().hex[:12]}"
    server.create(name, None)
    parts = conninfo_to_dict(server.dsn)
    address = {f"PG{key}": str(parts[name_]) for key, name_ in
               (("HOST", "host"), ("PORT", "port"), ("PASSWORD", "password")) if parts.get(name_)}
    subprocess.run(["bash", DEPLOY / "db-init.sh"], check=True, capture_output=True, text=True, env={
        **server.env, **address, "PSQL_BIN": str(PG_BIN / "psql"), "CRM_DB_DIR": str(CRM / "db"),
        "CRM_DEMO_ROLE_SQL": str(DEPLOY / "api-role.sql"), "CRM_DEMO_API_PASSWORD": API_PASSWORD,
        "POSTGRES_DB": name, "POSTGRES_USER": str(parts.get("user") or "postgres")})
    database = PgCluster(server, name)
    yield database
    database.close()


def _command(port: int) -> list[str]:
    """The very command of the image, on this machine and another port."""
    line = next(line for line in (DEPLOY / "Dockerfile").read_text().splitlines()
                if line.startswith("CMD "))
    command = json.loads(line.removeprefix("CMD "))
    command[0] = sys.executable
    command[command.index("--host") + 1] = "127.0.0.1"
    command[command.index("--port") + 1] = str(port)
    return command


@contextlib.contextmanager
def _api(dsn: str, *flags: str, app: str = "", **env: str) -> Iterator[tuple[subprocess.Popen[str], str]]:
    """The API as the image starts it, with only the settings given; stops it afterwards.
    ``app``: another application than the one of the image."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    own = {k: v for k, v in os.environ.items() if not k.startswith("CRM_")}
    command = [app if app and ":" in part else part for part in _command(port)]
    process = subprocess.Popen(
        [*command, *flags], cwd=CRM / "api", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**own, "CRM_DATABASE_URL": dsn, "CRM_UI_DIR": str(CRM / "ui"),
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
    with _api(_as_api(database), **_demo_env()) as (process, url):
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

def _fingerprint(database: PgCluster) -> str:
    from app import pgrest, public_demo

    with psycopg.connect(database.dsn, options=pgrest.session_options(read_only=True)) as conn:
        return public_demo.fingerprint(conn)


@pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "America/Anchorage"])
def test_the_marker_is_a_fresh_seed_in_any_time_zone(server: Server, zone: str) -> None:
    from app import public_demo

    database = server.database()
    _seed(database, zone)
    found = _fingerprint(database)
    database.close()
    assert found == public_demo.SEED_FINGERPRINT, (
        "the seed or the schema changed: check the demo, then set SEED_FINGERPRINT in "
        f"app/public_demo.py to {found}")


def _rows(database: PgCluster) -> dict[str, str]:
    """Every public table with all its rows as text, dates included."""
    with psycopg.connect(database.dsn) as conn:
        tables = [row[0] for row in conn.execute(
            "select c.oid::regclass::text from pg_class c where c.relkind = 'r' "
            "and c.relnamespace = 'public'::regnamespace")]
        return {table: conn.execute(f"select coalesce(string_agg(t::text, E'\\n' order by t::text), '') "
                                    f"from {table} t").fetchone()[0] for table in tables}


def test_a_second_load_of_the_seed_changes_nothing(server: Server, seeded: PgCluster) -> None:
    database = _copy(server, seeded)
    try:
        before = _rows(database)
        _seed(database)
        # crm_linker_state keeps the time of the last linking run, and the seed runs the linker.
        assert [table for table, rows in _rows(database).items() if rows != before[table]] in ([], ["crm_linker_state"])
    finally:
        database.close()


def test_everybody_in_the_demo_is_invented(server: Server, seeded: PgCluster) -> None:
    """A real contact pasted into a story is public the same day."""
    database = _copy(server, seeded)
    try:
        text = "\n".join(_rows(database).values())
        with psycopg.connect(database.dsn) as conn:
            names = [row[0] for row in conn.execute("select username from crm_bot_users where username is not null")]
    finally:
        database.close()
    assert names and [name for name in names if not name.startswith("demo_")] == []
    assert set(re.findall(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)*\.[a-zA-Zа-я]{2,})", text)) == {"example.com"}
    assert re.findall(r"https?://\S+|\bt\.me/\S+|\bwww\.\S+", text) == []
    assert re.findall(r"(?<![\w-])(?:\+7|8)[ (-]*\d{3}[ )-]*\d{3}[ -]?\d{2}[ -]?\d{2}(?![\w-])", text) == []


@pytest.mark.parametrize("column", ["crm_dm_messages.text", "crm_applications.name", "crm_people.display_name",
                                    "crm_agents.purpose", "crm_person_links.source_fp"])
def test_a_text_that_looks_generated_still_counts(server: Server, seeded: PgCluster, column: str) -> None:
    """A date, a uuid or a hash inside what a person reads is a part of the text, never left out."""
    table, name = column.split(".")
    database = _copy(server, seeded)
    found = set()
    for text in ("2026-01-01", "2026-02-02", "id 00000000-aaaa-4000-8000-000000000001",
                 "id 00000000-aaaa-4000-8000-000000000002", "x " + "a" * 32, "x " + "b" * 32):
        database.sql(f"update {table} set {name} = '{text}' "
                     f"where ctid = (select min(ctid) from {table})")
        found.add(_fingerprint(database))
    database.close()
    assert len(found) == 6


@pytest.mark.parametrize("change", [
    "insert into crm_waitlist (id, name, email, goals, source) values "
    "(gen_random_uuid(), 'Ещё Один', 'one@more.example', 'x', 'waiting')",
    "update crm_dm_messages set text = 'настоящий текст' where chat_tg_id = 9000000001 and msg_id = 11",
    "update crm_applications set email = 'someone@real.example' where tg_id = 9000000002",
    "delete from crm_lead_tags where tg_id = 9000000008",
    "insert into crm_api_keys (name, key_sha256, scopes) values ('real', repeat('a', 64), '{crm:write}')",
    "create table my_clients (phone text)",
    "create table my_clients (phone text); grant select on my_clients to crm_demo_api",
    "insert into crm_acq_touches (source_ref, kind, source, tg_id, occurred_at) "
    "select 'x' || n, 'bot_start', 'x', 100 + n, now() from generate_series(1, 1100) n",
], ids=["a person more", "a text edited", "an e-mail edited", "a row removed", "a key added",
        "a table added", "a table added and open", "a big table"])
def test_the_start_is_refused_on_anything_else(server: Server, seeded: PgCluster, change: str) -> None:
    database = _copy(server, seeded)
    database.sql(change)
    database.close()
    # Without the lifespan too: the check is not a hook that a flag of the server may skip.
    with _api(_as_api(database), "--lifespan", "off", **_demo_env()) as (process, url):
        assert "the database is not the demo seed" in _refused(process, url)


def test_the_start_is_refused_on_an_empty_crm(server: Server) -> None:
    database = server.database()
    subprocess.run([PG_BIN / "psql", database.dsn, "-X", "-q", "-1", "-f", DEPLOY / "api-role.sql"],
                   check=True, capture_output=True, env={**server.env, "CRM_DEMO_API_PASSWORD": API_PASSWORD})
    database.close()
    with _api(_as_api(database), **_demo_env()) as (process, url):
        assert "the database is not the demo seed" in _refused(process, url)


def test_the_owner_of_the_database_is_refused(seeded: PgCluster) -> None:
    """The password of the owner does not belong in the container that faces the internet."""
    with _api(seeded.dsn, **_demo_env()) as (process, url):
        assert "the database role may write" in _refused(process, url)


@pytest.mark.parametrize("right", [
    "grant insert on crm_people to crm_demo_api",
    "grant execute on function crm_add_note to crm_demo_api",
    "grant execute on function crm_agent_create to public",
    "grant create on schema public to crm_demo_api",
])
def test_a_role_with_one_right_to_write_is_refused(server: Server, seeded: PgCluster, right: str) -> None:
    database = _copy(server, seeded)
    database.sql(right)
    database.close()
    with _api(_as_api(database), **_demo_env()) as (process, url):
        assert "the database role may write" in _refused(process, url)


@pytest.mark.parametrize("value", ["false", None])
def test_the_image_starts_nothing_but_the_demo(seeded: PgCluster, value: str | None) -> None:
    env = _demo_env()
    del env["CRM_PUBLIC_DEMO"]
    with _api(_as_api(seeded), **env, **({"CRM_PUBLIC_DEMO": value} if value else {})) as (process, url):
        assert "CRM_PUBLIC_DEMO must be true" in _refused(process, url)


def test_another_schema_of_the_database_is_never_read(server: Server, seeded: PgCluster) -> None:
    """Tables of the same names in front of ``public`` by the settings of the database: the check
    and the pool look at the same place."""
    database = _copy(server, seeded)
    database.sql(f"""
        create schema real;
        create table real.crm_applications as select * from public.crm_applications;
        create table real.crm_people as select * from public.crm_people;
        update real.crm_applications set name = 'Настоящий Человек', email = 'real@person.example';
        update real.crm_people set display_name = 'Настоящий Человек';
        grant usage on schema real to {API_ROLE};
        grant select on all tables in schema real to {API_ROLE};
        alter database "{database.db}" set search_path = real, public;""")
    with _api(_as_api(database), **_demo_env()) as (process, url):
        _ready(process, url)
        people = httpx.get(f"{url}/api/v1/crm/persons").text
        assert "Анна Примерова" in people and "Настоящий" not in people
    database.close()


def test_a_database_changed_later_gets_no_new_connection(server: Server, seeded: PgCluster) -> None:
    from app import pgrest, public_demo

    database = _copy(server, seeded)
    rest = pgrest.PgRest(_as_api(database), read_only=True, check=public_demo.check_connection)
    rest.on_connection(public_demo.check_connection)
    rest.close()
    database.sql("update crm_applications set email = 'someone@real.example' where tg_id = 9000000002")
    rest = pgrest.PgRest(_as_api(database), read_only=True, check=public_demo.check_connection)
    with pytest.raises(PoolTimeout):
        rest.on_connection(lambda conn: conn.execute("select 1"))
    assert rest.handle("GET", "/rest/v1/crm_applications", "", "", b"")[0] == 503
    rest.close()
    database.close()


@pytest.mark.parametrize("name, value", [
    ("CRM_KEYS", "me:" + "a" * 64 + ":crm:write"),
    ("CRM_UI_PASSWORD", "owner password"),
    ("CRM_UI_KEY", "crmkey_screen"),
    ("CRM_PUBLIC_DEMO_KEY", "crmkey_a_key_of_a_real_crm_by_mistake"),
    ("CRM_PUBLIC_DEMO_KEY", ""),
    ("CRM_PUBLIC_DEMO_URL", ""),
    ("CRM_PUBLIC_DEMO_DIR", ""),
    ("CRM_UI_DIR", ""),
    ("CRM_UI_DIR", str(CRM)),
    ("CRM_UI_DIR", str(CRM / "ui" / "js")),
])
def test_a_setup_that_is_not_a_demo_is_refused(seeded: PgCluster, name: str, value: str) -> None:
    with _api(_as_api(seeded), **{**_demo_env(), name: value}) as (process, url):
        said = _refused(process, url)
    assert "CRM_PUBLIC_DEMO refused" in said and name in said
    # A refusal never prints a setting's value (the folder of the code is in every traceback).
    assert not value or name == "CRM_UI_DIR" or value not in said


def test_the_demo_is_off_unless_asked_for(server: Server, seeded: PgCluster) -> None:
    database = _copy(server, seeded)  # a normal API runs the linker: it changes its database
    with _api(database.dsn, app="app.main:app", CRM_UI_PASSWORD="p", CRM_UI_KEY="k") as (process, url):
        _ready(process, url)
        assert httpx.get(f"{url}/health").json() == {"status": "ok"}
        assert httpx.get(f"{url}/api/v1/session").json() == {"signed_in": False}
        assert httpx.get(f"{url}/api/v1/crm/persons").status_code == 401
        for method, path in _expected().PUBLIC_DEMO_ROUTES:
            assert httpx.request(method, url + path).status_code == 404, path
    database.close()


# ── what anybody can do with the running demo ────────────────────────────────

def test_the_health_proves_the_demo_and_its_database(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo
    assert web.get("/health").json() == {"status": "ok", "public_demo": True}
    # The healthcheck of the container looks for these very bytes.
    assert '"public_demo":true' in web.get("/health").text
    assert "'\\\"public_demo\\\":true'" in (DEPLOY / "docker-compose.yml").read_text()
    assert web.get("/crm/v1/health").json() == {"ok": True}
    assert web.get("/crm/v1/health", headers=_BEARER).json()["db"] == "ok"


def test_the_screen_is_its_page_styles_and_scripts_only(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo
    files = [path.relative_to(CRM / "ui").as_posix() for path in (CRM / "ui").rglob("*") if path.is_file()]
    served = {path for path in files if web.get(f"/ui/{path}", headers=_visitor()).status_code == 200}
    assert served == {path for path in files if path == "index.html" or path.startswith(("css/", "js/"))}
    assert "package.json" in files


def test_no_hidden_file_is_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from app import ui
    from app.config import settings

    for path in (".env", "js/.env", "js/.hidden/a.js", "js/.a.js", "keys/a.js", "js/a.js", "js/a.js.bak"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("x")
    web = Starlette()
    web.mount("/ui", ui._Files(directory=tmp_path, html=True))

    def served() -> set[str]:
        with TestClient(web) as client:
            return {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()
                    and client.get(f"/ui/{p.relative_to(tmp_path).as_posix()}").status_code == 200}

    assert len(served()) == 7  # a CRM of your own: as before
    monkeypatch.setattr(settings, "public_demo", True)
    assert served() == {"js/a.js"}


def test_the_contract_offers_no_write(demo: tuple[httpx.Client, PgCluster]) -> None:
    web, _ = demo
    headers = {**_BEARER, **_visitor()}
    document = web.get("/crm/v1/openapi.json", headers=headers).json()
    offered = {(method.upper(), path) for path, item in document["paths"].items() for method in item}
    expected = _expected()
    readable = {(method, path) for method, path, opens in expected.ROUTES if path.startswith("/crm/v1/") and (
        opens in (expected.READ, expected.DETAILS) or isinstance(opens, tuple) and expected.READ in opens)}
    assert offered == readable
    assert "writes" not in document["info"]["description"]
    model = web.get("/crm/v1/model", headers=headers).json()
    assert model["write_api"] is False and model["contact"]["enabled"] is False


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
    assert _fingerprint(database) == public_demo.SEED_FINGERPRINT


def test_no_other_key_opens_anything(server: Server, seeded: PgCluster) -> None:
    """The keys of the database are not asked: neither a second key nor more rights for the
    published one come from there."""
    database = _copy(server, seeded)
    other = "crmkey_test_written_by_hand"
    with _api(_as_api(database), **_demo_env()) as (process, url):
        _ready(process, url)
        for name, key in (("hand", other), ("public-demo", KEY)):
            digest = hashlib.sha256(key.encode()).hexdigest()
            database.sql("insert into crm_api_keys (name, key_sha256, scopes) values "
                         f"('{name}', '{digest}', '{{crm:read,crm:write,crm:founder}}')")
        answer = httpx.get(f"{url}/crm/v1/persons", headers={"Authorization": f"Bearer {other}"})
        assert answer.status_code == 401 and answer.json()["error"]["code"] == "UNAUTHORIZED"
        person = httpx.get(f"{url}/crm/v1/persons", headers=_BEARER).json()["items"][0]["person_id"]
        for path in (f"/crm/v1/persons/{person}/notes", "/crm/v1/agents"):
            refused = httpx.post(url + path, json={"body": "x", "kind": "summary", "name": "x"},
                                 headers={**_BEARER, "Idempotency-Key": str(uuid.uuid4())})
            assert refused.status_code == 403 and refused.json()["error"]["code"] == "FORBIDDEN_SCOPE"
        process.kill()
        log = process.communicate(timeout=30)[0]
    # A refused write is an everyday thing here: no error, no try to write it into the audit.
    assert "403" in log and "ERROR" not in log and "audit" not in log
    database.close()


def test_the_role_of_the_api_cannot_write(seeded: PgCluster) -> None:
    """Without the read-only session: the role itself has no right to change anything."""
    with psycopg.connect(_as_api(seeded), autocommit=True,
                         options="-c default_transaction_read_only=on") as conn:
        conn.execute("set default_transaction_read_only = off")
        assert conn.execute("show transaction_read_only").fetchone() == ("off",)

        def refused(statement: str) -> None:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)

        tables = [row[0] for row in conn.execute(
            "select relname from pg_class where relnamespace = 'public'::regnamespace and relkind = 'r'")]
        assert len(tables) > 40
        for table in tables:
            refused(f"insert into {table} default values")
            refused(f"delete from {table}")
            refused(f"truncate {table}")
            column = conn.execute("select attname from pg_attribute where attrelid = %s::regclass "
                                  "and attnum > 0 and attidentity = '' and attgenerated = ''", (table,)).fetchone()
            assert column
            refused(f'update {table} set "{column[0]}" = null')
        for statement in ("create table mine (x int)", "create temp table mine (x int)", "create schema mine",
                          "create role mine", "select nextval('crm_events_id_seq')", "select lo_create(0)",
                          "select lo_from_bytea(0, 'x')", "select pg_read_file('PG_VERSION')",
                          "copy crm_people to program 'true'", "alter role crm_demo_api createdb",
                          "select crm_add_note(null, '{}', '{}')", "select crm_record_order_payment("
                          "null, 1, now(), 'x', 1, 'x')", "select crm_gc(interval '1 day')"):
            refused(statement)
        opened = conn.execute(
            "select p.proname from pg_proc p where p.pronamespace = 'public'::regnamespace "
            "and p.provolatile = 'v' and has_function_privilege(p.oid, 'execute')").fetchall()
        assert opened == []


def test_a_busy_database_answers_soon_and_recovers(server: Server, seeded: PgCluster) -> None:
    """Nobody waits for a connection longer than about two seconds, and no query lives longer than five."""
    database = _copy(server, seeded)
    with _api(_as_api(database), **_demo_env(), CRM_DATABASE_POOL="1") as (process, url):
        _ready(process, url)
        with psycopg.connect(database.dsn) as holder:
            holder.execute("lock table crm_agents in access exclusive mode")
            answers: list[tuple[int, float]] = []

            def ask() -> None:
                started = time.monotonic()
                code = httpx.get(f"{url}/crm/v1/agents", headers=_BEARER, timeout=30).status_code
                answers.append((code, time.monotonic() - started))

            threads = [threading.Thread(target=ask) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        assert {code for code, _ in answers} == {503}
        took = sorted(seconds for _, seconds in answers)
        assert took[4] < 4 and took[5] < 8, took
        assert httpx.get(f"{url}/crm/v1/agents", headers=_BEARER).status_code == 200
    database.close()


def test_the_web_server_never_reads_a_forwarded_address(seeded: PgCluster) -> None:
    """The command of the image: who asks is decided by the API, and here no proxy is trusted."""
    env = {**_demo_env(), "TRUSTED_PROXY_IPS": ""}
    with _api(_as_api(seeded), **env) as (process, url), httpx.Client(base_url=url) as web:
        _ready(process, url)
        codes = [web.get("/crm/v1/model", headers={**_BEARER, "X-Forwarded-For": f"203.0.113.{n}"}).status_code
                 for n in range(61)]
    assert codes == [200] * 60 + [429]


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
