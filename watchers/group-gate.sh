#!/usr/bin/env bash
# group-gate.sh -- cheap check of group chats without a model; the logic lives in group_gate.py.
# Usage: group-gate.sh                          check and print a report
#        group-gate.sh --commit                 remember the last report as delivered
#        group-gate.sh --dismiss <chat_id>...   stop reminders until a client writes again
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$DIR/lib.sh"
load_config "$DIR"
exec "${PYTHON_BIN:-python3}" -X utf8 -I "$DIR/group_gate.py" "$@"
