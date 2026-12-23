"""Run test files in parallel processes and print one line per file: pytest for the API and
the MCP server, ``node --test`` for the screen (skipped, and said so, without Node.js 20+).

Usage: run_tests.py API_PYTHON MCP_PYTHON  (interpreters that have the test packages).
CRM_CHECK_JOBS sets the number of processes, by default the cores of the machine, at most 6.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("run_tests")
CRM = Path(__file__).resolve().parents[1]
SUMMARY = re.compile(r"\d+ (?:passed|failed|error).*")
NODE_COUNT = re.compile(r"^# (pass|fail) (\d+)$", re.M)


def run(job: tuple[str, Path]) -> tuple[Path, int, str, float]:
    """One pytest process for one file: the file, its exit code, the output, the seconds."""
    program, path = job
    started = time.monotonic()
    pytest = ["-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
    options = ["--test", "--test-reporter=tap"] if path.suffix == ".mjs" else pytest
    done = subprocess.run(
        [program, *options, str(path)],
        cwd=path.parents[1], capture_output=True, text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    output = done.stdout + done.stderr
    counts = dict(NODE_COUNT.findall(done.stdout))
    if counts:
        output += f"\n{counts['pass']} passed, {counts['fail']} failed"
    return path, done.returncode, output, time.monotonic() - started


def _node() -> str | None:
    """Node.js 20+ or None: its test runner needs no packages."""
    node = shutil.which("node")
    if node is None:
        return None
    version = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    found = re.match(r"v(\d+)\.", version)
    return node if found and int(found[1]) >= 20 else None


def main(api_python: str, mcp_python: str) -> int:
    """Run every file, the biggest first; 1 when any of them failed."""
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    jobs = [(api_python, p) for p in (CRM / "api" / "tests").glob("test_*.py")]
    jobs += [(mcp_python, p) for p in (CRM / "mcp" / "tests").glob("test_*.py")]
    node = _node()
    if node:
        jobs += [(node, p) for p in (CRM / "ui" / "tests").glob("*.test.mjs")]
    else:
        log.info("SKIPPED ui: Node.js 20+ not found, the screen's tests did not run")
    jobs.sort(key=lambda job: -job[1].stat().st_size)
    workers = int(os.environ.get("CRM_CHECK_JOBS") or min(6, os.cpu_count() or 2))
    passed, bad = 0, 0
    with ThreadPoolExecutor(workers) as pool:
        for path, code, output, seconds in pool.map(run, jobs):
            found = SUMMARY.findall(output)
            line = found[-1] if found else "no summary"
            log.info("%s %-6s %-28s %5.1f s  %s", "ok  " if code == 0 else "FAIL",
                     path.parents[1].name, path.name.split(".")[0], seconds, line)
            passed += sum(int(n) for n in re.findall(r"(\d+) passed", line))
            if code != 0:
                bad += 1
                log.info("%s", output[-6000:])
    log.info("tests: %d passed, %d files, %d files failed", passed, len(jobs), bad)
    return 1 if bad or not jobs else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
