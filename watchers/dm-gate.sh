#!/usr/bin/env bash
# dm-gate.sh -- cheap check of private messages without a model; the logic lives in dm_gate.py.
# Usage: dm-gate.sh                          check and print a report
#        dm-gate.sh --commit                 remember the last report as delivered
#        dm-gate.sh --dismiss <chat_id>...   stay silent until a new message arrives
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$DIR/lib.sh"
load_config "$DIR"
exec "${PYTHON_BIN:-python3}" -X utf8 -I "$DIR/dm_gate.py" "$@"
