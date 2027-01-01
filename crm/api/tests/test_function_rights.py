"""Functions with the owner's rights (SECURITY DEFINER) are closed to every other role of the database."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from collections.abc import Iterator

import pytest
from psycopg.conninfo import make_conninfo

from app import crm_keys, pgrest
from tests.pgrest_harness import PG_BIN, SCHEMA, PgCluster, PgRestStub, Server

_DEFINER = "pg_proc p where p.pronamespace = 'public'::regnamespace and p.prosecdef"
RIGHTS = (SCHEMA / "99_function_rights.sql")


def test_nobody_else_may_run_a_function_with_the_rights_of_the_owner(pg: PgCluster) -> None:
    assert int(pg.value(f"select count(*) from {_DEFINER}")) > 90
    opened = pg.sql(f"select p.oid::regprocedure from {_DEFINER} "
                    "and has_function_privilege('public', p.oid, 'execute') order by 1").stdout
    assert opened == ""


def test_the_rights_are_the_last_file_of_the_schema() -> None:
    """A function of a later file would stay open until the next update."""
    assert sorted(SCHEMA.glob("*.sql"))[-1] == RIGHTS


def test_the_role_of_the_api_keeps_its_functions(pg: PgCluster) -> None:
    """An update run by another role (a superuser) must not lock the API out: it owns the tables."""
    out = pg.sql(f"""
        begin;
        create role crm_test_api;
        create role crm_test_stranger;
        grant usage on schema public to crm_test_api, crm_test_stranger;
        alter table public.crm_people owner to crm_test_api;
        grant execute on function public.crm_dm_source_facts(bigint[]) to public;
        {RIGHTS.read_text(encoding="utf-8")}
        select count(*) from {_DEFINER} and not has_function_privilege('crm_test_api', p.oid, 'execute');
        select count(*) from {_DEFINER} and has_function_privilege('crm_test_stranger', p.oid, 'execute');
        set role crm_test_api;
        select public.crm_dm_source_facts(array[1]::bigint[]) is null;
        reset role;
        rollback;""").stdout
    assert out.split() == ["0", "0", "t"]


def test_a_stranger_is_refused(pg: PgCluster) -> None:
    refused = pg.sql("""
        begin;
        create role crm_test_stranger;
        grant usage on schema public to crm_test_stranger;
        set role crm_test_stranger;
        select public.crm_dm_source_facts(array[1]::bigint[]);
        rollback;""", check=False)
    assert "permission denied for function crm_dm_source_facts" in refused.stderr


ROLES = tuple(f"crm_test_{name}_{os.getpid()}" for name in ("api", "late", "group"))
API, LATE, GROUP = ROLES


@pytest.fixture
def older(server: Server) -> Iterator[PgCluster]:
    """An installed CRM from before this file: every role may run every function."""
    database = server.database()
    database.sql(f"""
        do $$ declare f regprocedure; begin
          for f in select p.oid::regprocedure from {_DEFINER} loop
            execute format('grant execute on function %s to public', f);
          end loop;
        end $$;
        insert into crm_api_keys (name, key_sha256, scopes)
        values ('screen', '{hashlib.sha256(b"crmkey_x").hexdigest()}', array['crm:read']);""")
    for role in ROLES:
        database.sql(f"create role {role} login; grant usage on schema public to {role}")
    yield database
    for role in ROLES:
        database.sql(f"drop owned by {role}; drop role {role}")
    database.close()


def _update(database: PgCluster) -> subprocess.CompletedProcess[str]:
    return subprocess.run([SCHEMA.parent / "install.sh"], capture_output=True, text=True,
                          env={**os.environ, "CRM_DATABASE_URL": database.dsn, "PSQL_BIN": str(PG_BIN / "psql")})


def _key_works(database: PgCluster, role: str) -> bool:
    """The key check of the API itself, connected as this role."""
    with PgRestStub(database):
        before, pgrest._shared = pgrest._shared, pgrest.PgRest(make_conninfo(database.dsn, user=role))
        crm_keys.invalidate_lookups()
        try:
            found = asyncio.run(crm_keys._lookup(hashlib.sha256(b"crmkey_x").digest(), None))
            return found["key"]["name"] == "screen"
        except crm_keys.AppError as refused:
            assert refused.status_code == 503
            return False
        finally:
            pgrest._shared.close()
            pgrest._shared = before


@pytest.mark.parametrize("tables", [
    "grant select, insert, update, delete on all tables in schema public to {api}",
    "grant select on all tables in schema public to {api}",
    "grant pg_read_all_data, pg_write_all_data to {api}",
    "grant select, insert on all tables in schema public to {group}; grant {group} to {api}",
])
def test_an_api_with_a_role_of_its_own_works_after_the_update(older: PgCluster, tables: str) -> None:
    older.sql(tables.format(api=API, group=GROUP))
    assert _key_works(older, API)
    done = _update(older)
    assert done.returncode == 0, done.stderr
    assert _key_works(older, API)
    assert "keeps the functions of the CRM" in done.stderr
    assert older.value(f"select count(*) from {_DEFINER} and has_function_privilege('public', p.oid, 'execute')") == "0"
    # A reader that comes later gets the tables, not the functions; the API keeps its own.
    older.sql(f"grant select on all tables in schema public to {LATE}")
    assert _update(older).returncode == 0
    assert (_key_works(older, API), _key_works(older, LATE)) == (True, False)


def test_tables_open_to_everybody_stop_the_update_before_any_change(older: PgCluster) -> None:
    older.sql("grant select on crm_people to public")
    done = _update(older)
    assert done.returncode != 0 and "nothing was changed" in done.stderr
    assert _key_works(older, API)
