"""The throwaway stand of one verify run: own processes, PostgreSQL, the CRM API and the checks.

Everything lives in temporary folders and listens on this machine only. The settings of the
caller (CRM_*, PG*, watcher variables) never reach the processes started here.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CRM = ROOT / "crm"
LOG = logging.getLogger("verify")
# Only these of the caller's variables reach a child: nothing that could point at real data.
KEPT_ENV = ("PATH", "HOME", "TMPDIR", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_DATA_HOME",
            "SSL_CERT_FILE", "HTTPS_PROXY", "HTTP_PROXY")


class Unavailable(Exception):
    """A tool of this machine is missing: that part is not checked (never a pass)."""


class Interrupted(BaseException):
    """SIGINT, SIGTERM or SIGHUP: stop what we started and leave."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class Processes:
    """Every process of the run, each in its own group, stopped by its number."""

    def __init__(self) -> None:
        self.started: list[subprocess.Popen[str]] = []
        self.pending: int | None = None
        self.starting = False
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, self._signalled)

    def _signalled(self, signum: int, _frame: object) -> None:
        if self.starting:  # never between a start and its record: it would leave an orphan
            self.pending = signum
            return
        raise Interrupted(signum)

    def spawn(self, command: Sequence[str | Path], **options: Any) -> subprocess.Popen[str]:
        """Start a process in its own group and remember it."""
        self.starting = True
        try:
            process = subprocess.Popen([str(word) for word in command], text=True,
                                       start_new_session=True, **options)
            self.started.append(process)
        finally:
            self.starting = False
        if self.pending is not None:
            raise Interrupted(self.pending)
        return process

    def run(self, command: Sequence[str | Path], *, env: dict[str, str], stdin: str | None = None,
            cwd: Path | None = None, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        """Run to the end; the output is returned, never printed."""
        process = self.spawn(command, env=env, cwd=cwd, stdin=subprocess.PIPE if stdin is not None
                             else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop(process, signal.SIGKILL)
            raise
        self.stop(process)  # a child it left behind goes with its group
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def stop(self, process: subprocess.Popen[str], first: int = signal.SIGTERM) -> None:
        """Stop one process group: ``first``, then SIGKILL after five seconds."""
        if process.poll() is None:
            self._signal(process, first)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._signal(process, signal.SIGKILL)
                process.wait(timeout=5)
        else:
            self._signal(process, signal.SIGKILL)
        if process in self.started:
            self.started.remove(process)

    @staticmethod
    def _signal(process: subprocess.Popen[str], signum: int) -> None:
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            pass

    def stop_all(self) -> None:
        """Stop everything, the newest first. Further signals are ignored meanwhile."""
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)
        for process in reversed(list(self.started)):
            # PostgreSQL: SIGQUIT is its «immediate» shutdown, it takes its backends along.
            first = signal.SIGQUIT if Path(str(process.args[0])).name == "postgres" else signal.SIGTERM
            self.stop(process, first)


@dataclass
class Report:
    """The checks of one stage. A stage that checked nothing has not passed."""

    stage: str
    passed: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def check(self, rule: str, expected: object, got: object) -> bool:
        """One fact: what a person expects (written by hand) against what happened."""
        if expected == got:
            self.passed.append(rule)
            return True
        self.failures.append(f"{rule}: ждали {expected!r}, вышло {got!r}")
        LOG.info("  FAIL %s: %s", self.stage, self.failures[-1])
        return False

    def true(self, rule: str, condition: bool, got: object = "") -> bool:
        """A fact that is simply true or false; ``got`` explains the failure."""
        if condition:
            self.passed.append(rule)
            return True
        self.failures.append(f"{rule}: вышло {str(got)[:600]}")
        LOG.info("  FAIL %s: %s", self.stage, self.failures[-1])
        return False

    def crashed(self) -> None:
        """An error inside the stage is a failure, never a pass."""
        self.failures.append("стадия оборвалась:\n" + traceback.format_exc()[-2500:])
        LOG.info("  FAIL %s: %s", self.stage, self.failures[-1])

    def skip(self, reason: str) -> None:
        """Something that could not be checked here."""
        self.skipped.append(reason)
        LOG.info("  НЕ ПРОВЕРЕНО %s: %s", self.stage, reason)

    @property
    def verdict(self) -> str:
        """fail | unchecked | pass – in this order of strength."""
        if self.failures:
            return "fail"
        if self.skipped:
            return "unchecked"
        return "pass" if self.passed else "fail"


@dataclass
class Reply:
    """An answer of the API."""

    status: int
    body: Any
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def code(self) -> str:
        """The stable error code, empty on success."""
        error = self.body.get("error") if isinstance(self.body, dict) else None
        return str(error.get("code", "")) if isinstance(error, dict) else ""

    @property
    def refusal(self) -> tuple[int, str]:
        """Status and code together: what a refusal is compared by."""
        return self.status, self.code


def free_port() -> int:
    """A port of 127.0.0.1 nobody listens on right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def find_postgres() -> Path:
    """The folder of initdb, postgres, psql of version 16 or newer."""
    candidates = [os.environ.get("PG_BIN", "")]
    found = shutil.which("initdb")
    if found:
        candidates.append(str(Path(found).parent))
    for base in ("/opt/homebrew/opt", "/usr/local/opt"):
        candidates += [f"{base}/postgresql@{n}/bin" for n in range(18, 15, -1)]
    candidates += [f"/usr/lib/postgresql/{n}/bin" for n in range(18, 15, -1)]
    candidates += [f"/usr/pgsql-{n}/bin" for n in range(18, 15, -1)]
    for folder in filter(None, candidates):
        path = Path(folder)
        if all((path / tool).is_file() for tool in ("initdb", "postgres", "psql", "createdb", "pg_isready")):
            return path
    raise Unavailable("нет программ PostgreSQL 16+: поставьте postgresql-16 или задайте PG_BIN")


class Stand:
    """The shared part of a run: packages, one PostgreSQL with a template database."""

    def __init__(self, processes: Processes, results: Path) -> None:
        self.processes = processes
        self.results = results
        if not shutil.which("uv"):
            raise Unavailable("нет uv: https://docs.astral.sh/uv/")
        self.pg = find_postgres()
        base = os.environ.get("TMPDIR") or "/tmp"
        # The database socket lives here and its full name is limited to about 100 bytes.
        self.tmp = Path(tempfile.mkdtemp(prefix="crmv.", dir=base if len(base) <= 60 else "/tmp"))
        self.env = {name: os.environ[name] for name in KEPT_ENV if name in os.environ}
        self.env.update(LANG="C", LC_ALL="C", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                        PGPASSFILE=str(self.tmp / "no-pgpass"))
        self._databases = 0
        self._python: Path | None = None
        self._mcp: Path | None = None
        self._server: subprocess.Popen[str] | None = None

    def close(self) -> None:
        """Stop the processes, then remove the data."""
        self.processes.stop_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def must(self, command: Sequence[str | Path], *, stdin: str | None = None,
             env: dict[str, str] | None = None, cwd: Path | None = None, timeout: float = 300) -> str:
        """A step of the setup that has to work."""
        done = self.processes.run(command, env=env or self.env, stdin=stdin, cwd=cwd, timeout=timeout)
        if done.returncode != 0:
            raise RuntimeError(f"{Path(str(command[0])).name}: код {done.returncode}\n"
                               f"{(done.stderr or done.stdout)[-2000:]}")
        return done.stdout

    def _packages(self, command: list[str | Path], env: dict[str, str]) -> None:
        """uv from its cache; the network only when the cache lacks a package."""
        offline = self.processes.run([*command, "--offline"], env=env, timeout=600)
        if offline.returncode != 0:
            self.must(command, env=env, timeout=600)

    @property
    def python(self) -> Path:
        """An interpreter with the packages of the API."""
        if self._python is None:
            venv = self.tmp / "api-venv"
            self.must(["uv", "venv", "-q", "--python", "3.12", venv], timeout=600)
            self._packages(["uv", "pip", "install", "-q", "--python", venv / "bin" / "python",
                            "-r", CRM / "api" / "requirements.txt"], self.env)
            self._python = venv / "bin" / "python"
        return self._python

    @property
    def mcp_python(self) -> Path:
        """An interpreter with the packages of the MCP server."""
        if self._mcp is None:
            venv = self.tmp / "mcp-venv"
            self._packages(["uv", "sync", "-q", "--frozen", "--python", "3.12", "--project", CRM / "mcp"],
                           {**self.env, "UV_PROJECT_ENVIRONMENT": str(venv)})
            self._mcp = venv / "bin" / "python"
        return self._mcp

    def psql(self, database: str, sql: str) -> str:
        """Run SQL, the answer as bare text."""
        return self.must([self.pg / "psql", "-h", self.tmp, "-U", "postgres", "-d", database, "-X",
                          "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"], stdin=sql).strip()

    def _start_postgres(self) -> None:
        data = self.tmp / "pg"
        self.must([self.pg / "initdb", "-D", data, "-U", "postgres", "-A", "trust", "-E", "UTF8",
                   "--no-sync", "--no-locale"])
        with (self.results / "postgres.log").open("w", encoding="utf-8") as log:
            self._server = self.processes.spawn(
                [self.pg / "postgres", "-D", data, "-k", self.tmp, "-c", "listen_addresses=",
                 "-c", "fsync=off"], env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        for _ in range(200):
            if self.processes.run([self.pg / "pg_isready", "-h", self.tmp], env=self.env).returncode == 0:
                return
            if self._server.poll() is not None:
                break
            time.sleep(0.05)
        raise RuntimeError("PostgreSQL не запустился, см. postgres.log в папке с итогом")

    def empty_database(self) -> str:
        """A new database with nothing in it."""
        if self._server is None:
            self._start_postgres()
        self._databases += 1
        name = f"d{self._databases}"
        self.must([self.pg / "createdb", "-h", self.tmp, "-U", "postgres", name])
        return name

    def crm_database(self, *, demo: bool = False) -> str:
        """A new database with the schema installed by the script of the README."""
        name = self.empty_database()
        env = {**self.env, "CRM_DATABASE_URL": f"host={self.tmp} user=postgres dbname={name}",
               "PSQL_BIN": str(self.pg / "psql")}
        self.must([CRM / "db" / "install.sh", *(["--demo"] if demo else [])], env=env)
        return name


class Crm:
    """One CRM API on its own database."""

    def __init__(self, stand: Stand, name: str, *, demo: bool = False, screen: bool = False,
                 flags: dict[str, str] | None = None) -> None:
        self.stand = stand
        self.database = stand.crm_database(demo=demo)
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.password = secrets.token_urlsafe(18)
        self.screen_key = self.key("screen", "crm:read") if screen else ""
        env = {**stand.env,
               "CRM_DATABASE_URL": f"host={stand.tmp} user=postgres dbname={self.database}",
               "FOUNDER_TG_ID": "900000001",
               # The request limits would cut a long run short; they are not what is checked here.
               "PUBLIC_RL_ENABLED": "false",
               **(flags or {})}
        if screen:
            env.update(CRM_UI_DIR=str(CRM / "ui"), CRM_UI_PASSWORD=self.password,
                       CRM_UI_KEY=self.screen_key)
        self.env = env
        with (stand.results / f"api-{name}.log").open("w", encoding="utf-8") as log:
            self.process = stand.processes.spawn(
                [stand.python, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port",
                 str(self.port)], cwd=CRM / "api", env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        for _ in range(300):
            try:
                if self.call("GET", "/health").status == 200:
                    return
            except OSError:
                pass
            if self.process.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError(f"API не запустился, см. api-{name}.log в папке с итогом")

    def routes(self) -> list[tuple[str, str]]:
        """(method, path) of everything this application serves, asked from the application."""
        out = self.stand.must([self.stand.python, "-I", ROOT / "scripts" / "verify" / "list_routes.py"],
                              env=self.env, cwd=CRM / "api")
        return [(method, path) for method, path in json.loads(out.strip().splitlines()[-1])]

    def close(self) -> None:
        """Stop this API."""
        self.stand.processes.stop(self.process)

    def sql(self, query: str) -> str:
        """Ask the database of this API."""
        return self.stand.psql(self.database, query)

    def count(self, table_and_condition: str) -> int:
        """Rows of a table: ``count("crm_events where kind = 'x'")``."""
        return int(self.sql(f"select count(*) from public.{table_and_condition}"))

    def key(self, name: str, scopes: str) -> str:
        """Issue a key the way the README does: key_sql.sh with the digest, then psql."""
        value = "crmkey_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(value.encode()).hexdigest()
        sql = self.stand.must([CRM / "scripts" / "key_sql.sh", "add", name, scopes], stdin=digest)
        self.sql(sql)
        return value

    def call(self, method: str, path: str, key: str = "", body: object = None, *,
             idem: str = "", headers: dict[str, str] | None = None) -> Reply:
        """One request. A write of /crm/v1 gets a new Idempotency-Key unless one is given."""
        sent = dict(headers or {})
        if key:
            sent["Authorization"] = f"Bearer {key}"
        if method in ("POST", "PATCH") and path.startswith("/crm/v1/"):
            sent.setdefault("Idempotency-Key", idem or str(uuid.uuid4()))
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url + path, data=data, headers=sent, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        try:
            with opener.open(request, timeout=30) as answer:
                status, raw, got = answer.status, answer.read(), answer.headers
        except urllib.error.HTTPError as error:
            status, raw, got = error.code, error.read(), error.headers
        try:
            parsed: Any = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw.decode("utf-8", "replace")
        return Reply(status, parsed, {name.lower(): value for name, value in got.items()})


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: object) -> None:
        return None
