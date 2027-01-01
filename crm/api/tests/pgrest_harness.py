"""A throwaway PostgreSQL and one database per test module.

``Server`` is either a temporary cluster made from the local PostgreSQL 16 binaries
(``TEST_POSTGRES_BIN``, else the usual Homebrew / Debian paths) or, with
``CRM_TEST_DATABASE_URL`` set, an existing server where the tests may create and drop
databases of their own (``crm_test_*``). The schema of ``crm/db/schema`` is installed once
into a template; every module gets a copy of it.

``PgCluster`` is that copy: ``sql`` / ``value`` behave as ``psql -At -c``. ``PgRestStub``
points the application at it through the real ``app.pgrest`` and records the calls.
"""

from __future__ import annotations

import os
import queue
import select
import shlex
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.pq import ExecStatus
from psycopg.pq.abc import PGresult

from app import http_pool, pgrest

SCHEMA = Path(__file__).resolve().parents[2] / "db" / "schema"
_PG_BIN_DEFAULTS = ("/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin",
                    "/usr/lib/postgresql/16/bin", "/usr/lib/postgresql/17/bin")
_FAILED = (ExecStatus.FATAL_ERROR, ExecStatus.BAD_RESPONSE)


def _pg_bin() -> Path:
    """The PostgreSQL bin dir: the env override, else the first installed default."""
    override = os.environ.get("TEST_POSTGRES_BIN")
    if override:
        return Path(override)
    found = shutil.which("initdb")
    candidates = [*map(Path, _PG_BIN_DEFAULTS), *([Path(found).parent] if found else [])]
    return next((c for c in candidates if (c / "initdb").exists()), candidates[0])


PG_BIN = _pg_bin()


def pg_available() -> bool:
    """True when there is a server to test on: an external one or local binaries."""
    return bool(os.environ.get("CRM_TEST_DATABASE_URL")) or (PG_BIN / "initdb").exists()


class Server:
    """The PostgreSQL server of one test run, with the CRM schema in a template."""

    def __init__(self) -> None:
        self.env = {**os.environ, "LC_ALL": "C"}
        self.dsn = os.environ.get("CRM_TEST_DATABASE_URL", "")
        self._dir: Path | None = None
        self._made: list[str] = []
        self._run = uuid.uuid4().hex[:8]
        self.template = f"crm_test_{self._run}_template"

    def _tool(self, tool: str, *args: object) -> None:
        subprocess.run([str(PG_BIN / tool), *map(str, args)], capture_output=True, text=True,
                       check=True, env=self.env)

    def __enter__(self) -> Server:
        if not self.dsn:
            # Short path: Unix socket paths are limited to ~104 bytes.
            self._dir = Path(tempfile.mkdtemp(prefix="crm-pg-"))
            data = self._dir / "data"
            self._tool("initdb", "-D", data, "-U", "postgres", "-A", "trust", "--no-locale",
                       "-E", "UTF8", "--no-sync")
            self._tool("pg_ctl", "-D", data, "-l", self._dir / "server.log", "-o",
                       f"-k {shlex.quote(str(self._dir))} -c listen_addresses='' -c fsync=off "
                       "-c max_connections=300", "-w", "start")
            self.dsn = make_conninfo(host=str(self._dir), user="postgres", dbname="postgres")
        self.create(self.template, None)
        with psycopg.connect(self.dsn_of(self.template)) as conn:
            for path in sorted(SCHEMA.glob("*.sql")):
                conn.execute(path.read_text())
        return self

    def __exit__(self, *exc: object) -> None:
        if self._dir is not None:
            self._tool("pg_ctl", "-D", self._dir / "data", "-m", "immediate", "-w", "stop")
            shutil.rmtree(self._dir, ignore_errors=True)
            return
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            for name in self._made:
                conn.execute(f'drop database if exists "{name}" with (force)')

    def dsn_of(self, database: str) -> str:
        """The connection string of one database of this server, in UTC."""
        return make_conninfo(self.dsn, dbname=database, options="-c timezone=UTC")

    def create(self, name: str, template: str | None) -> None:
        """Create a database (a copy of ``template`` when given)."""
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            source = f' template "{template}"' if template else ""
            conn.execute(f'create database "{name}"{source}')
        self._made.append(name)

    def database(self) -> PgCluster:
        """A fresh database with the schema and nothing else."""
        name = f"crm_test_{self._run}_{len(self._made)}"
        self.create(name, self.template)
        return PgCluster(self, name)


def _result(conn: psycopg.Connection) -> PGresult | None:
    """The next result, waited for on the socket: ``get_result`` alone would hold the
    GIL while another thread's transaction has the lock this one needs."""
    while conn.pgconn.flush():
        select.select([], [conn.pgconn.socket], [])
    while conn.pgconn.is_busy():
        select.select([conn.pgconn.socket], [], [])
        conn.pgconn.consume_input()
    return conn.pgconn.get_result()


class PgCluster:
    """One test database: run SQL the way ``psql -At -c`` does."""

    def __init__(self, server: Server, db: str) -> None:
        self.db = db
        self.dsn = server.dsn_of(db)
        self.env = server.env
        parts = conninfo_to_dict(self.dsn)
        self.socket_dir = str(parts.get("host") or "")
        self._idle: queue.SimpleQueue[psycopg.Connection] = queue.SimpleQueue()
        self._rest: RecordingRest | None = None

    def close(self) -> None:
        """Drop the connections (the server drops the database)."""
        if self._rest is not None:
            self._rest.close()
        while not self._idle.empty():
            self._idle.get_nowait().close()

    def rest(self) -> RecordingRest:
        """The application's own database layer over this database."""
        if self._rest is None:
            self._rest = RecordingRest(self.dsn)
        return self._rest

    def run(self, tool: str, *args: object,
            check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run a PostgreSQL client program."""
        return subprocess.run([str(PG_BIN / tool), *map(str, args)], capture_output=True,
                              text=True, check=check, env=self.env)

    def sql(self, statement: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Run statements in a clean session, one implicit transaction."""
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = psycopg.connect(self.dsn, autocommit=True)
        lines: list[str] = []
        error = ""
        notices: list[str] = []
        conn.pgconn.notice_handler = lambda r: notices.append(
            (r.error_message or b"").decode(errors="replace"))
        conn.pgconn.send_query(statement.encode())
        while (res := _result(conn)) is not None:
            if res.status in _FAILED:
                error = (res.error_message or b"ERROR").decode(errors="replace")
            for row in range(res.ntuples):
                lines.append("|".join((res.get_value(row, col) or b"").decode()
                                      for col in range(res.nfields)))
        if conn.pgconn.transaction_status != 0:
            conn.pgconn.exec_(b"rollback")
        conn.pgconn.exec_(b"discard all")
        self._idle.put(conn)
        out = "".join(f"{line}\n" for line in lines)
        done = subprocess.CompletedProcess([statement], 3 if error else 0, out,
                                           "".join(notices) + error)
        if error and check:
            raise subprocess.CalledProcessError(3, statement[:400], out, error)
        return done

    def value(self, statement: str) -> str:
        """The trimmed output of ``sql``."""
        return self.sql(statement).stdout.strip()


@dataclass
class Call:
    """One recorded database request of the application."""

    method: str
    table: str
    status: int = 0


class RecordingRest(pgrest.PgRest):
    """``app.pgrest`` that remembers what was asked."""

    def __init__(self, dsn: str) -> None:
        super().__init__(dsn, size=20)
        self.calls: list[Call] = []

    def handle(self, method: str, path: str, query: str, prefer: str,
               raw: bytes) -> tuple[int, str]:
        status, body = super().handle(method, path, query, prefer, raw)
        self.calls.append(Call(method, path.rstrip("/").rsplit("/", 1)[-1], status))
        return status, body

    def forget(self) -> None:
        """Empty the log and the cached function signatures."""
        self.calls.clear()
        self._functions.clear()


class PgRestStub:
    """``with PgRestStub(pg) as stub:`` – the application reads and writes ``pg``."""

    # What ``settings.postgrest_url`` must be for the in-process layer.
    url = ""

    def __init__(self, pg: PgCluster) -> None:
        self._rest = pg.rest()
        self._before: pgrest.PgRest | None = None

    @property
    def calls(self) -> list[Call]:
        """Every request since the stub was entered."""
        return self._rest.calls

    def __enter__(self) -> PgRestStub:
        self._rest.forget()
        http_pool._clients.clear()
        self._before = pgrest._shared
        pgrest._shared = self._rest
        return self

    def __exit__(self, *exc: object) -> None:
        http_pool._clients.clear()
        pgrest._shared = self._before
