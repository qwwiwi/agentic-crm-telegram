"""crm/scripts/backup.sh and restore.sh: a copy outside the repository, for its owner only, and its way
back into a new database."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from tests.pgrest_harness import PG_BIN, PgCluster, Server

CRM = Path(__file__).resolve().parents[2]
# Stands for docker: runs the program of the container here. The words are checked by the script below.
DOCKER = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
[ "$1 $2 $3 $4" = "compose exec -T db" ] || exit 64
shift 4
program="$1"; shift
case "$program" in
  pg_dump) [ "$*" = "-U crm -d crm -Fc" ] || exit 64; exec "$FAKE_PG/pg_dump" -Fc "$FAKE_DSN" ;;
  pg_restore)
    if [ "$1 $2 $3" = "-U crm -d" ]; then base="$4"; shift 4; set -- -d "$FAKE_DSN dbname=$base" "$@"; fi
    exec "$FAKE_PG/pg_restore" "$@" ;;
  createdb) [ "$1 $2" = "-U crm" ] || exit 64; exec "$FAKE_PG/createdb" --maintenance-db="$FAKE_DSN" "$3" ;;
esac
exit 64
"""


def _program(home: Path, name: str, text: str) -> Path:
    """Put a program of the test before the real ones."""
    (home / "bin").mkdir(exist_ok=True)
    path = home / "bin" / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)
    return path


def _run(pg: PgCluster, home: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return _call(pg, home, [str(CRM / "scripts" / "backup.sh"), *args], **env)


def _call(pg: PgCluster, home: Path, command: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    bin_dir = _program(home, "docker", DOCKER).parent
    return subprocess.run(
        command, capture_output=True, text=True, timeout=60, cwd=CRM,
        env={"PATH": f"{bin_dir}:{PG_BIN}:/usr/bin:/bin", "HOME": str(home), "CRM_DATABASE_URL": pg.dsn,
             "FAKE_LOG": str(home / "docker.log"), "FAKE_PG": str(PG_BIN), "FAKE_DSN": pg.dsn, **env})


@pytest.mark.parametrize("mode", [[], ["--docker"]])
def test_the_copy_is_closed_and_can_be_restored(pg: PgCluster, server: Server, tmp_path: Path,
                                                mode: list[str]) -> None:
    pg.sql("insert into crm_people (display_name) values ('Анна Пример')")
    people = pg.value("select count(*) from crm_people")
    done = _run(pg, tmp_path, *mode, **({"CRM_DATABASE_URL": ""} if mode else {}))
    assert done.returncode == 0, done.stderr
    copy, = (tmp_path / "crm-backups").glob("*/*")
    assert str(copy.resolve()) in done.stdout
    assert (copy.stat().st_mode & 0o777, copy.parent.stat().st_mode & 0o777) == (0o600, 0o700)
    assert (tmp_path / "docker.log").exists() == bool(mode)
    empty = f"crm_test_restored_{len(mode)}_{os.getpid()}"
    server.create(empty, None)
    restored = PgCluster(server, empty)
    restored.run("pg_restore", "--no-owner", "-d", restored.dsn, copy)
    assert restored.value("select count(*) from crm_people") == people
    restored.close()


@pytest.mark.parametrize(("mode", "env"), [
    ([], {"CRM_DATABASE_URL": "host=/nowhere dbname=none"}), ([], {"CRM_DATABASE_URL": ""}),
    (["--docker"], {"FAKE_DSN": "host=/nowhere dbname=none"}), (["--dokcer"], {}),
])
def test_a_failure_is_loud_and_leaves_no_empty_copy(pg: PgCluster, tmp_path: Path, mode: list[str],
                                                    env: dict[str, str]) -> None:
    done = _run(pg, tmp_path, *mode, **env)
    assert done.returncode != 0 and done.stderr
    folder = tmp_path / "crm-backups"
    assert not folder.exists() or list(folder.iterdir()) == []


def test_the_repository_is_refused(pg: PgCluster, tmp_path: Path) -> None:
    here = tmp_path.resolve()
    (here / "link").symlink_to(CRM)
    around = os.path.relpath(CRM, here)
    for inside in (CRM / "backups-of-test", CRM.parent, here / "link" / "backups-of-test",
                   f"{here}/missing/../{around}/backups-of-test", f"{here}/link/missing/../backups-of-test"):
        done = _run(pg, tmp_path, CRM_BACKUP_DIR=str(inside))
        assert done.returncode != 0 and "репозитор" in done.stderr, inside
    assert not (CRM / "backups-of-test").exists() and not (here / "missing").exists()


def test_two_copies_of_one_second_and_a_folder_of_yours(pg: PgCluster, tmp_path: Path) -> None:
    _program(tmp_path, "date", "#!/bin/sh\necho 20300101-000000\n")
    yours = tmp_path / "yours"
    yours.mkdir(mode=0o755)
    yours.chmod(0o755)
    said = [_run(pg, tmp_path, CRM_BACKUP_DIR=str(yours)) for _ in range(2)]
    assert [done.returncode for done in said] == [0, 0], said
    copies = sorted(yours.rglob("*.dump"))
    assert len(copies) == 2
    assert yours.stat().st_mode & 0o777 == 0o755
    assert {c.parent.stat().st_mode & 0o777 for c in copies} == {0o700}


def _copy(pg: PgCluster, home: Path) -> Path:
    done = _run(pg, home)
    assert done.returncode == 0, done.stderr
    return next((home / "crm-backups").rglob("*.dump"))


def _databases(pg: PgCluster) -> set[str]:
    return set(pg.sql("select datname from pg_database where datname like 'crm\\_restored\\_%'").stdout.split())


@pytest.mark.parametrize("form", ["words", "url", "url with options", "--docker"])
def test_restore_makes_a_new_database(pg: PgCluster, server: Server, tmp_path: Path, form: str) -> None:
    people = pg.value("select count(*) from crm_people")
    url = f"postgresql:///{pg.db}?host={pg.socket_dir}&user=postgres"
    dsn = {"url": f"postgresql://postgres@{pg.socket_dir.replace('/', '%2F')}/{pg.db}",
           "url with options": url}.get(form, pg.dsn)
    words = ["--docker"] if form == "--docker" else []
    before = _databases(pg)
    done = _call(pg, tmp_path, [str(CRM / "scripts" / "restore.sh"), *words, str(_copy(pg, tmp_path))],
                 CRM_DATABASE_URL=dsn)
    assert done.returncode == 0, done.stderr
    made, = _databases(pg) - before
    assert made in done.stdout
    restored = PgCluster(server, made)
    try:
        assert restored.value("select count(*) from crm_people") == people
    finally:
        restored.close()


def test_a_restore_that_fails_changes_nothing(pg: PgCluster, server: Server, tmp_path: Path) -> None:
    copy = _copy(pg, tmp_path)
    script = str(CRM / "scripts" / "restore.sh")
    before = _databases(pg)
    createdb = _program(tmp_path, "createdb", "#!/bin/sh\nexit 1\n")
    filled = _program(tmp_path, "pg_restore", '#!/bin/sh\ntouch "$HOME/filled"\n')
    assert _call(pg, tmp_path, [script, str(copy)]).returncode != 0
    assert not (tmp_path / "filled").exists() and _databases(pg) == before
    createdb.unlink()
    filled.unlink()
    # The end of the copy is lost: the tables of its beginning must not stay.
    copy.write_bytes(copy.read_bytes()[:-20000])
    broken = _call(pg, tmp_path, [script, str(copy)])
    assert broken.returncode != 0
    made, = _databases(pg) - before
    assert made in broken.stderr
    empty = PgCluster(server, made)
    try:
        assert empty.value("select count(*) from pg_tables where schemaname = 'public'") == "0"
    finally:
        empty.close()


def test_the_restore_of_the_readme_never_fills_a_database_that_exists(pg: PgCluster, server: Server,
                                                                       tmp_path: Path) -> None:
    """The words of README, run as they are pasted: a second time, with a database of the first one there."""
    text = (CRM / "README.md").read_text(encoding="utf-8").split("**Если нужно восстановить.**")[1]
    block = text.split("```bash\n")[1].split("```")[0]
    server.create("crm_restored", None)
    yours = PgCluster(server, "crm_restored")
    try:
        yours.sql("create table keep (note text)")
        pasted = re.sub(r"~/crm-backups/\S+", str(_copy(pg, tmp_path)), block)
        _call(pg, tmp_path, ["bash", "-c", pasted], PGHOST=pg.socket_dir, PGUSER="postgres")
        assert yours.sql("select tablename from pg_tables where schemaname = 'public'").stdout.split() == ["keep"]
    finally:
        yours.close()
