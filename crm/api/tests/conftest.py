"""Shared fixtures: the test server, one database per module, clean process state."""

from __future__ import annotations

import os
from collections.abc import Iterator

# Dead values BEFORE app.config is imported: no exported variable can point a test run at
# a real database. The tests reach only the databases that tests/pgrest_harness.py makes.
os.environ.update({"CRM_DATABASE_URL": "postgresql://127.0.0.1:9/none", "CRM_POSTGREST_URL": "",
                   "CRM_POSTGREST_KEY": "", "CRM_KEYS": "", "CRM_UI_PASSWORD": "",
                   "CRM_UI_KEY": "", "PUBLIC_RL_ENABLED": "false"})

import pytest  # noqa: E402

from app import http_pool, pgrest, ratelimit  # noqa: E402
from tests.pgrest_harness import PgCluster, Server, pg_available  # noqa: E402


@pytest.fixture(scope="session")
def server() -> Iterator[Server]:
    """The PostgreSQL server of this run."""
    if not pg_available():
        pytest.fail("no PostgreSQL 16: install it, set TEST_POSTGRES_BIN, or give an existing "
                    "server in CRM_TEST_DATABASE_URL")
    with Server() as srv:
        yield srv


@pytest.fixture(scope="module")
def pg(server: Server) -> Iterator[PgCluster]:
    """A fresh database with the schema, shared by one test module."""
    cluster = server.database()
    yield cluster
    cluster.close()


class _NoDatabase:
    """The database of a test that asked for none: down, and at once."""

    def handle(self, *_: object) -> tuple[int, str]:
        return 503, '{"code": "PGRST000", "message": "database unavailable"}'

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_process_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(pgrest, "_shared", _NoDatabase())
    # An httpx client is bound to the event loop it was made in; every test has its own.
    http_pool._clients.clear()
    ratelimit.reset_for_tests()
    yield
    http_pool._clients.clear()
