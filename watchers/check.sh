#!/usr/bin/env bash
# check.sh -- local checks: shell syntax, shellcheck (if installed), offline tests.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
export PYTHONDONTWRITEBYTECODE=1

echo "== bash -n"
for script in ./*.sh; do
  bash -n "$script"
done

echo "== shellcheck"
if command -v shellcheck >/dev/null 2>&1; then
  shellcheck -x ./*.sh
else
  echo "not installed, skipped"
fi

echo "== tests"
"${PYTHON_BIN:-python3}" -m unittest discover -s tests -v

echo "OK"
