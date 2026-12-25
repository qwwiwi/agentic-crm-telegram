"""Prove that the CRM works on this machine, on invented data; leave nothing running.

Usage: verify.py [--short] [stage ...]
Exit: 0 passed, 1 failed, 2 something was not checked, 128+N stopped by signal N.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I leaves it out

import stage_contact  # noqa: E402
import stage_keys  # noqa: E402
import stage_people  # noqa: E402
import stage_screen  # noqa: E402
import stage_watcher  # noqa: E402
from harness import LOG, Interrupted, Processes, Report, Stand, Unavailable  # noqa: E402

STAGES = {"keys": stage_keys.run, "contact": stage_contact.run, "people": stage_people.run,
          "watcher": stage_watcher.run, "screen": stage_screen.run}
SHORT_LEAVES_OUT = ("Короткий проход не проверяет: все маршруты против всех ключей, отзыв ключа на ходу, "
                    "MCP, закрытых людей, отправку мимо CRM, сторожа групп, тяжёлые случаи сторожа лички, "
                    "долги, агентов и «Режим показа» на экране.")


def _results_folder() -> Path:
    """Outside the repository: the folder of the background job, else a temporary one."""
    job = os.environ.get("AGENT_JOBS_JOB_DIR")
    if job and Path(job).is_dir() and os.access(job, os.W_OK):
        folder = Path(job) / f"verify-{os.getpid()}"
        folder.mkdir(exist_ok=True)
        return folder
    return Path(tempfile.mkdtemp(prefix="crm-verify-"))


def _write(folder: Path, reports: list[Report]) -> None:
    lines: list[str] = []
    for report in reports:
        lines += [f"== {report.stage}: {report.verdict}"]
        lines += [f"ok   {rule}" for rule in report.passed]
        lines += [f"FAIL {rule}" for rule in report.failures]
        lines += [f"НЕ ПРОВЕРЕНО {rule}" for rule in report.skipped]
    (folder / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    """Run the chosen stages one by one and give the verdict."""
    parser = argparse.ArgumentParser(prog="scripts/verify/run.sh", description="Живая проверка CRM")
    parser.add_argument("--short", action="store_true", help="короткий проход, меньше минуты")
    parser.add_argument("stages", nargs="*", metavar="стадия", help=", ".join(STAGES))
    args = parser.parse_args(argv)
    if unknown := [name for name in args.stages if name not in STAGES]:
        parser.error(f"нет такой стадии: {', '.join(unknown)}. Есть: {', '.join(STAGES)}")
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    chosen = [name for name in STAGES if not args.stages or name in args.stages]
    started = time.monotonic()
    folder = _results_folder()
    processes = Processes()
    reports: list[Report] = []
    stand: Stand | None = None
    try:
        try:
            stand = Stand(processes, folder)
        except Unavailable as missing:
            LOG.info("Ничего не проверено: %s", missing)
            return 2
        for name in chosen:
            report = Report(name)
            reports.append(report)
            begun = time.monotonic()
            LOG.info("== %s", name)
            try:
                STAGES[name](stand, report, not args.short)
            except Unavailable as missing:
                report.skip(str(missing))
            except Exception:  # noqa: BLE001 - any error of a stage is its failure
                report.crashed()
            verdict = {"pass": "прошло", "fail": "НЕ ПРОШЛО", "unchecked": "проверено не всё"}[report.verdict]
            LOG.info("   %s: %d проверок, не прошло %d, %.0f с", verdict, len(report.passed) + len(report.failures),
                     len(report.failures), time.monotonic() - begun)
    except Interrupted as stop:
        LOG.info("\nПрервано сигналом %d: ничего не считается проверенным", stop.signum)
        return 128 + stop.signum
    finally:
        if stand is not None:
            stand.close()
        else:
            processes.stop_all()
        _write(folder, reports)

    failed = [r.stage for r in reports if r.verdict == "fail"]
    skipped = [f"{r.stage} – {reason}" for r in reports for reason in r.skipped]
    mode = "короткий" if args.short else "полный"
    seconds = time.monotonic() - started
    LOG.info("")
    if args.short:
        LOG.info(SHORT_LEAVES_OUT)
    if args.stages:
        LOG.info("Запущены только стадии: %s. Это не весь проход.", ", ".join(chosen))
    for line in skipped:
        LOG.info("Не проверено: %s", line)
    if failed:
        code, word = 1, f"НЕ ПРОШЛО ({', '.join(failed)})"
    elif skipped:
        code, word = 2, "ПРОВЕРЕНО НЕ ВСЁ"
    else:
        code, word = 0, "ПРОШЛО"
    LOG.info("Итог: %s, %s, %.0f с", word, mode, seconds)
    LOG.info("Папка с итогом и снимками: %s", folder)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
