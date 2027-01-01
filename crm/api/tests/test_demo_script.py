"""crm/demo.sh: the demo of the quick start has a PostgreSQL of its own and never touches another one."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests.pgrest_harness import PG_BIN, PgCluster, Server

CRM = Path(__file__).resolve().parents[2]


@pytest.fixture
def folder() -> Iterator[Path]:
    """A TMPDIR with a space, short: the name of a database socket is limited to about 100 bytes."""
    with tempfile.TemporaryDirectory(prefix="crm t-", dir="/tmp") as made:
        yield Path(made)


@pytest.fixture(scope="module")
def yours(server: Server) -> Iterator[PgCluster]:
    """A database named as the old demo named its own, with a row in it."""
    server.create("crm_demo", None)
    database = PgCluster(server, "crm_demo")
    database.sql("create table keep (note text); insert into keep values ('mine')")
    yield database
    database.close()


def _env(folder: Path, yours: PgCluster) -> dict[str, str]:
    """The terminal of a person whose settings all point at their own server."""
    return {**os.environ, "TMPDIR": str(folder), "PG_BIN": str(PG_BIN), "PGHOST": yours.socket_dir,
            "PGHOSTADDR": "127.0.0.1", "PGPORT": "5999", "PGUSER": "postgres", "PGDATABASE": "crm_demo",
            "CRM_DATABASE_URL": yours.dsn}


def _tables(database: PgCluster) -> list[str]:
    return database.sql("select tablename from pg_tables where schemaname = 'public'").stdout.split()


def test_the_demo_leaves_your_databases_alone(folder: Path, yours: PgCluster) -> None:
    demo = subprocess.Popen([CRM / "demo.sh"], env=_env(folder, yours), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        assert demo.stdout is not None
        said = ""
        for line in demo.stdout:
            said += line
            if "Ctrl+C" in line:
                break
        found = re.search(r"claude --mcp-config '([^']+)'", said)
        assert found, said
        config = Path(found[1])
        assert folder in config.parents
        assert (config.stat().st_mode & 0o777, config.parent.stat().st_mode & 0o777) == (0o600, 0o700)
        server = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["crm-demo"]
        people = httpx.get(f"{server['env']['CRM_URL']}/crm/v1/persons",
                           headers={"Authorization": f"Bearer {server['env']['CRM_KEY']}"}).json()
        assert people["total"] == 10
        # The agent starts this very command: it has to find the server and the content map.
        started = subprocess.run([server["command"], "-c", "import crm_mcp.server"], cwd="/",
                                 env={**os.environ, **server["env"]}, capture_output=True, text=True)
        assert started.returncode == 0, started.stderr
        assert Path(server["env"]["CRM_CONTENT_MAP"]).is_file()
        demo.send_signal(signal.SIGINT)
        demo.communicate(timeout=30)
    finally:
        demo.kill()
    assert list(folder.iterdir()) == []
    assert _tables(yours) == ["keep"]
    assert yours.value("select note from keep") == "mine"


def test_a_failed_start_stops_at_once_and_leaves_nothing(folder: Path, yours: PgCluster) -> None:
    broken = folder / "bin"
    broken.mkdir()
    for tool in ("initdb", "pg_ctl", "psql", "createdb"):
        (broken / tool).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (broken / tool).chmod(0o700)
    done = subprocess.run([CRM / "demo.sh"], env={**_env(folder, yours), "PG_BIN": str(broken)},
                          capture_output=True, text=True, timeout=120)
    assert done.returncode != 0
    assert "claude --mcp-config" not in done.stdout
    assert [p.name for p in folder.iterdir()] == ["bin"]
    assert _tables(yours) == ["keep"]


def test_demo_people_are_not_loaded_into_an_installed_crm(pg: PgCluster) -> None:
    done = subprocess.run([CRM / "db" / "install.sh", "--demo"], capture_output=True, text=True,
                          env={**os.environ, "CRM_DATABASE_URL": pg.dsn, "PSQL_BIN": str(PG_BIN / "psql")})
    assert done.returncode != 0
    assert "--demo" in done.stderr
    assert pg.value("select count(*) from crm_people") == "0"
