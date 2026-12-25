#!/usr/bin/env bash
# Live check of the CRM on invented data: scripts/verify/run.sh [--short] [stage ...]
# The stages and the exit codes: .claude/skills/verify/SKILL.md
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON" >/dev/null; then
  echo "Ничего не проверено: нет python3 (3.9+)" >&2
  exit 2
fi
# exec: a signal reaches the run itself, which stops what it started.
exec "$PYTHON" -I -B -X utf8 "$DIR/verify.py" "$@"
