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

die() { echo "check: $*" >&2; exit 1; }

find_pg() {
  local dir
  for dir in "${PG_BIN:-}" "$(dirname "$(command -v initdb || echo /none)")" \
             /opt/homebrew/opt/postgresql@1[6-9]/bin /usr/local/opt/postgresql@1[6-9]/bin \
             /usr/lib/postgresql/1[6-9]/bin /usr/pgsql-1[6-9]/bin; do
    if [[ -n "$dir" && -x "$dir/initdb" && -x "$dir/pg_ctl" && -x "$dir/psql" ]]; then
      echo "$dir"; return
    fi
  done
  die "PostgreSQL 16+ programs not found: install postgresql-16 or set PG_BIN"
}

command -v uv >/dev/null || die "uv not found: https://docs.astral.sh/uv/"
command -v curl >/dev/null || die "curl not found"
PG="$(find_pg)"
export TEST_POSTGRES_BIN="$PG"
# initdb refuses to run as root.
[[ "$(id -u)" != 0 ]] || die "run it as an ordinary user, not root"

BASE="${TMPDIR:-/tmp}"
# The database socket lives here, and its full name is limited to about 100 bytes.
if (( ${#BASE} > 72 )); then BASE=/tmp; fi
TMP="$(mktemp -d "${BASE%/}/crm.XXXXXX")"
API_PID=""
cleanup() {
  if [[ -n "$API_PID" ]]; then kill "$API_PID" 2>/dev/null || true; wait "$API_PID" 2>/dev/null || true; fi
  if [[ -f "$TMP/pg/postmaster.pid" ]]; then "$PG/pg_ctl" -D "$TMP/pg" -m immediate stop >/dev/null || true; fi
  rm -rf "$TMP"
}
trap cleanup EXIT

echo "== packages"
uv venv -q --python 3.12 "$TMP/api"
uv pip install -q --python "$TMP/api/bin/python" -r "$CRM/api/requirements-dev.txt"
UV_PROJECT_ENVIRONMENT="$TMP/mcp" uv sync -q --frozen --python 3.12 --project "$CRM/mcp"

echo "== database"
"$PG/initdb" -D "$TMP/pg" -U postgres -A trust -E UTF8 --no-sync >/dev/null
"$PG/pg_ctl" -D "$TMP/pg" -w -l "$TMP/pg.log" \
  -o "-k $TMP -c listen_addresses= -c fsync=off" start >/dev/null
"$PG/createdb" -h "$TMP" -U postgres crm
export CRM_DATABASE_URL="host=$TMP user=postgres dbname=crm"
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
for _ in $(seq 100); do
  if curl -fsS "$CRM_URL/health" >/dev/null 2>&1; then break; fi
  kill -0 "$API_PID" 2>/dev/null || { cat "$TMP/api.log"; die "the API did not start"; }
  sleep 0.1
done

echo "== demo data through the API, the screen and the MCP server"
"$TMP/mcp/bin/python" "$CRM/scripts/smoke.py" || { tail -n 40 "$TMP/api.log"; die "the demo check failed"; }

echo "== tests"
# The tests start their own databases and must not see this one.
env -u CRM_DATABASE_URL -u CRM_URL -u CRM_KEY -u CRM_OWNER_KEY -u CRM_UI_PASSWORD \
  "$TMP/api/bin/python" "$CRM/scripts/run_tests.py" "$TMP/api/bin/python" "$TMP/mcp/bin/python"

echo "check: OK"
