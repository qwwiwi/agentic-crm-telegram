"""``crm/scripts/key_sql.sh``: the SQL it prints stores and rotates a key, never the key."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from app import crm_keys
from tests.pgrest_harness import PG_BIN, PgCluster

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "key_sql.sh"
KEY, NEW = "crmkey_first", "crmkey_second"


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], input=stdin, capture_output=True, text=True)


def test_the_script_knows_every_scope_of_the_api() -> None:
    listed = re.search(r"SCOPES=\(([^)]+)\)", SCRIPT.read_text())
    assert listed is not None
    assert set(listed[1].split()) == crm_keys.SCOPES


def test_add_then_rotate_store_the_digest(pg: PgCluster) -> None:
    added = _run(_sha(KEY), "add", "sales-agent", "crm:read,crm:write", "first key")
    assert added.returncode == 0, added.stderr
    pg.sql(added.stdout)
    row = pg.value("select key_sha256 || ' ' || array_to_string(scopes, ',') || ' ' || note "
                   "from crm_api_keys where name = 'sales-agent'")
    assert row.strip() == f"{_sha(KEY)} crm:read,crm:write first key"
    rotated = _run(_sha(NEW) + "\n", "rotate", "sales-agent")
    assert rotated.returncode == 0, rotated.stderr
    pg.sql(rotated.stdout)
    assert pg.value("select key_sha256 from crm_api_keys").strip() == _sha(NEW)


def test_a_key_instead_of_its_digest_is_refused() -> None:
    out = _run(KEY, "add", "sales-agent", "crm:read")
    assert out.returncode == 2 and "digest" in out.stderr and KEY not in out.stdout + out.stderr


def test_an_unknown_scope_and_a_bad_name_are_refused() -> None:
    assert "unknown scope" in _run(_sha(KEY), "add", "a", "crm:everything").stderr
    assert _run(_sha(KEY), "add", "x'; drop table crm_people; --", "crm:read").returncode == 2


def test_the_key_step_of_the_readme_can_be_repeated(pg: PgCluster, tmp_path: Path) -> None:
    """The blocks as they are pasted: a repeat keeps the key, the replacement changes file and base together."""
    step = (SCRIPT.parents[1] / "README.md").read_text(encoding="utf-8").split("### 3. ")[1].split("### 4. ")[0]
    add, replace = [b.split("```")[0] for b in step.split("```bash\n")[1:] if "key_sql.sh" in b]
    (tmp_path / "scripts").symlink_to(SCRIPT.parent)
    key = tmp_path / "keys" / "sales-agent"
    pg.sql("delete from crm_api_keys")

    def paste(block: str, url: str = pg.dsn) -> str:
        subprocess.run(["bash", "-c", block], cwd=tmp_path, capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{PG_BIN}:{os.environ['PATH']}", "CRM_DATABASE_URL": url})
        assert pg.value("select key_sha256 from crm_api_keys") == _sha(key.read_text())
        return key.read_text()

    first = paste(add)
    assert paste(add) == first
    assert paste(replace, "host=/nowhere") == first
    assert paste(replace) != first
