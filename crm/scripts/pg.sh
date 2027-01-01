#!/usr/bin/env bash
# A throwaway PostgreSQL for check.sh and demo.sh. Source it, do not run it.
# It lives in a folder of its own and listens on a socket inside that folder only.

# Settings of your own server must not lead the programs there: PGHOSTADDR wins even over a named host.
unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSWORD PGSERVICE PGSERVICEFILE PGOPTIONS PGDATA

die() { echo "$(basename "$0" .sh): $*" >&2; exit 1; }

# need_programs -- uv, curl and an ordinary user; the folder with PostgreSQL goes to PG
need_programs() {
  command -v uv >/dev/null || die "uv not found: https://docs.astral.sh/uv/"
  command -v curl >/dev/null || die "curl not found"
  PG="$(find_pg)"
  # initdb refuses to run as root.
  [[ "$(id -u)" != 0 ]] || die "run it as an ordinary user, not root"
}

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

# new_folder <prefix> -- a new private folder with a name nobody has; prints its path
new_folder() {
  local base="${TMPDIR:-/tmp}"
  # The database socket lives there, and its full name is limited to about 100 bytes.
  if (( ${#base} > 72 )); then base=/tmp; fi
  mktemp -d "${base%/}/$1.XXXXXX"
}

# start_pg <folder> -- a new server with an empty database crm; its address goes to CRM_DATABASE_URL
start_pg() {
  "$PG/initdb" -D "$1/pg" -U postgres -A trust -E UTF8 --no-sync >/dev/null
  # pg_ctl hands -o to a shell, the address is words too: a path with a space is quoted for each of them.
  "$PG/pg_ctl" -D "$1/pg" -w -l "$1/pg.log" \
    -o "-k $(printf %q "$1") -c listen_addresses= -c fsync=off" start >/dev/null
  "$PG/createdb" -h "$1" -U postgres crm
  export CRM_DATABASE_URL="host='$1' user=postgres dbname=crm"
}

# stop_pg <folder>
stop_pg() {
  if [[ -f "$1/pg/postmaster.pid" ]]; then "$PG/pg_ctl" -D "$1/pg" -m immediate stop >/dev/null || true; fi
}

# wait_for_api <url> <pid> <log>
wait_for_api() {
  local _
  for _ in $(seq 100); do
    if curl -fsS "$1/health" >/dev/null 2>&1; then return; fi
    kill -0 "$2" 2>/dev/null || break
    sleep 0.1
  done
  cat "$3" >&2
  die "the API did not start"
}
