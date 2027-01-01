"""The files of ``crm/public-demo`` that run on a server or on the computer of a visitor."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "public-demo"
# A docker that only writes down what it was asked. ``ps`` and ``inspect`` answer from files.
_DOCKER = """#!/usr/bin/env bash
echo "$* [${DOCKER_HOST:-}${COMPOSE_FILE:-}${COMPOSE_PROJECT_NAME:-}${CRM_DEMO_DB_PASSWORD:-}]" >> "$STUB/asked"
case " $* " in
  *" up "*) exit "$(cat "$STUB/up")" ;;
  *" compose "*) ;;
  *" ps "*) cat "$STUB/containers" ;;
  *" inspect "*) cat "$STUB/label" ;;
esac
"""


@pytest.fixture
def stand(tmp_path: Path) -> Path:
    """A copy of the demo folder and a stub of docker in front of the PATH."""
    shutil.copytree(DEPLOY, tmp_path / "public-demo")
    (tmp_path / "public-demo" / ".env").write_text("")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text(_DOCKER)
    (tmp_path / "bin" / "docker").chmod(0o755)
    for name, text in (("containers", ""), ("label", ""), ("up", "0"), ("asked", "")):
        (tmp_path / name).write_text(text)
    return tmp_path


def _reset(stand: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    done = subprocess.run(["bash", stand / "public-demo" / "reset.sh"], cwd="/", capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{stand / 'bin'}:{os.environ['PATH']}", "STUB": str(stand),
                               **env})
    return done, (stand / "asked").read_text().splitlines()


def test_reset_is_of_this_folder_whatever_the_shell_says(stand: Path) -> None:
    folder = (stand / "public-demo").resolve()
    (stand / "containers").write_text("aaa\nbbb\n")
    (stand / "label").write_text(f"crm-demo|{folder}/docker-compose.yml\n")
    done, asked = _reset(stand, COMPOSE_FILE="/other.yml", COMPOSE_PROJECT_NAME="other",
                         DOCKER_HOST="tcp://other:2375", DOCKER_CONTEXT="other", CRM_DEMO_DB_PASSWORD="other")
    assert done.returncode == 0, done.stderr
    compose = (f"--context default compose --project-directory {folder} --env-file {folder}/.env "
               f"-f {folder}/docker-compose.yml -p crm-demo")
    assert [line for line in asked if " compose " in line] == [
        f"{compose} down []", f"{compose} up -d --wait --wait-timeout 180 []"]
    assert all(line.startswith("--context default ") and line.endswith(" []") for line in asked)
    assert sum(" inspect " in line for line in asked) == 2


@pytest.mark.parametrize("label", ["crm-demo|/srv/another/docker-compose.yml", "other|{file}", "|"])
def test_reset_stops_nothing_of_somebody_else(stand: Path, label: str) -> None:
    (stand / "containers").write_text("aaa\n")
    (stand / "label").write_text(label.format(file=(stand / "public-demo").resolve() / "docker-compose.yml"))
    done, asked = _reset(stand)
    assert done.returncode != 0 and "nothing was stopped" in done.stderr
    assert not any(" compose " in line for line in asked)


def test_reset_says_that_the_demo_did_not_start(stand: Path) -> None:
    (stand / "up").write_text("1")
    done, _ = _reset(stand)
    assert done.returncode == 1 and "FAILED" in done.stderr and "done" not in done.stdout


def test_reset_needs_its_settings(stand: Path) -> None:
    (stand / "public-demo" / ".env").unlink()
    done, asked = _reset(stand)
    assert done.returncode == 1 and asked == []


def test_the_password_of_the_owner_stays_with_the_database() -> None:
    compose = (DEPLOY / "docker-compose.yml").read_text()
    database, api = compose.split("\n  api:\n")
    assert "CRM_DEMO_DB_PASSWORD" in database and "CRM_DEMO_DB_PASSWORD" not in api
    assert "postgresql://crm_demo_api:" in api


def test_the_settings_file_for_one_run_is_json_in_any_folder(tmp_path: Path) -> None:
    """The block of the page, pasted in a folder whose name needs escaping in JSON."""
    text = (DEPLOY / "site" / "agent.md").read_text(encoding="utf-8")
    block = next(b for b in re.findall(r"```bash\n(.*?)```", text, re.S) if "crm-demo.mcp.json" in b)
    command, start = block.rstrip("\n").rsplit("\n", 1)
    assert start == "claude --strict-mcp-config --mcp-config crm-demo.mcp.json"
    folder = tmp_path / 'it\'s "odd" \\ $HOME'
    folder.mkdir()
    subprocess.run(["bash", "-c", command], cwd=folder, check=True)
    server = json.loads((folder / "crm-demo.mcp.json").read_text())["mcpServers"]["crm-demo"]
    assert Path(server["args"][3]) == folder.resolve() / "crm" / "mcp"
    assert server["env"]["CRM_URL"] == "__CRM_URL__"
