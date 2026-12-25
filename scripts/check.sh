#!/usr/bin/env bash
# Every check of the repository: the project standard, the CRM, the watchers, the bot.
# All of them run even after a failure; the exit code is 1 when any of them failed.
# Needs uv and PostgreSQL; the bot's check wants version 16 (crm/check.sh, oko-bot/README.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# The bot's check refuses to start without it, and its export refuses a path with a link: /var of macOS is one.
TMPDIR="$(cd "${TMPDIR:-/tmp}" && pwd -P)"
export TMPDIR
trap 'echo "check: прервано" >&2; exit 130' INT TERM HUP

failed=""
run() {
  echo "== $*"
  if "$@"; then
    echo "== прошло: $*"
  else
    echo "== НЕ ПРОШЛО (код $?): $*"
    failed="$failed [$*]"
  fi
}

run python3 -I scripts/check_standard.py .
run crm/check.sh
run watchers/check.sh
run oko-bot/scripts/check.sh

if [[ -n "$failed" ]]; then
  echo "check: не прошли:$failed"
  exit 1
fi
echo "check: всё прошло"
