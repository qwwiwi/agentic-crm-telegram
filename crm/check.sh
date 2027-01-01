#!/usr/bin/env bash
# Prove that the CRM works on this machine: a throwaway PostgreSQL, the schema, the demo
# data, the API, the screen, the MCP server, all tests. Leaves nothing behind. Exit 0 = everything passed.
# Needs: uv, PostgreSQL 16+ programs (initdb, pg_ctl, psql), curl. No Docker. The tests of
# the screen also need Node.js 20+; without it they are skipped with a note.
#   PG_BIN=/path/to/postgresql/bin   when they are not found by themselves
#   CRM_CHECK_JOBS=4                 how many test processes run at once
set -euo pipefail

CRM="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export LC_ALL=C

# shellcheck source=scripts/pg.sh
. "$CRM/scripts/pg.sh"
need_programs
export TEST_POSTGRES_BIN="$PG"

TMP="$(new_folder crm)"
API_PID=""
cleanup() {
  if [[ -n "$API_PID" ]]; then kill "$API_PID" 2>/dev/null || true; wait "$API_PID" 2>/dev/null || true; fi
  stop_pg "$TMP"
  rm -rf "$TMP"
}
trap cleanup EXIT

echo "== packages"
uv venv -q --python 3.12 "$TMP/api"
uv pip install -q --python "$TMP/api/bin/python" -r "$CRM/api/requirements-dev.txt"
UV_PROJECT_ENVIRONMENT="$TMP/mcp" uv sync -q --frozen --python 3.12 --project "$CRM/mcp"

echo "== database"
start_pg "$TMP"
PSQL_BIN="$PG/psql" "$CRM/db/install.sh" --demo

echo "== API"
key() { "$TMP/api/bin/python" -c 'import secrets; print(secrets.token_urlsafe(24))'; }
sha() { "$TMP/api/bin/python" -c 'import hashlib, os; print(hashlib.sha256(os.environ["K"].encode()).hexdigest())'; }
CRM_KEY="$(key)"; CRM_OWNER_KEY="$(key)"; CRM_UI_PASSWORD="$(key)"
PORT="$("$TMP/api/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
export CRM_KEY CRM_OWNER_KEY CRM_UI_PASSWORD CRM_URL="http://127.0.0.1:$PORT"
RW="crm:read|crm:write|crm:contact"
(
  cd "$CRM/api"
  CRM_KEYS="demo-agent:$(K="$CRM_KEY" sha):$RW,demo-owner:$(K="$CRM_OWNER_KEY" sha):$RW|crm:founder" \
  CRM_UI_DIR="$CRM/ui" CRM_UI_KEY="$CRM_OWNER_KEY" FOUNDER_TG_ID=900000001 PYTHONDONTWRITEBYTECODE=1 \
  exec "$TMP/api/bin/python" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
) >"$TMP/api.log" 2>&1 &
API_PID=$!
wait_for_api "$CRM_URL" "$API_PID" "$TMP/api.log"

echo "== demo data through the API, the screen and the MCP server"
"$TMP/mcp/bin/python" "$CRM/scripts/smoke.py" || { tail -n 40 "$TMP/api.log"; die "the demo check failed"; }

echo "== tests"
# The tests start their own databases and must not see this one.
env -u CRM_DATABASE_URL -u CRM_URL -u CRM_KEY -u CRM_OWNER_KEY -u CRM_UI_PASSWORD \
  "$TMP/api/bin/python" "$CRM/scripts/run_tests.py" "$TMP/api/bin/python" "$TMP/mcp/bin/python"

echo "check: OK"
