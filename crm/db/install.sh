#!/usr/bin/env bash
# Install the CRM schema into an EMPTY PostgreSQL 16+ database, or bring an installed one up to
# date: the files from 09 on may be applied again and again.
# Usage: CRM_DATABASE_URL=postgresql://user:pass@host:5432/crm db/install.sh [--demo]
# --demo adds invented people, into an empty database only: never into an installed CRM.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${CRM_DATABASE_URL:?set CRM_DATABASE_URL to the target database}"
PSQL=("${PSQL_BIN:-psql}" "$CRM_DATABASE_URL" -X -q -v ON_ERROR_STOP=1)

if [[ "$("${PSQL[@]}" -At -c "select to_regclass('public.crm_people') is not null")" == "t" ]]; then
  if [[ "${1:-}" == "--demo" ]]; then
    echo "install: the CRM is already installed here, --demo needs an empty database; nothing was changed" >&2
    exit 1
  fi
  args=()
  for f in "$DIR"/schema/*.sql; do
    if [[ "$(basename "$f")" > "09" ]]; then args+=(-f "$f"); fi
  done
  "${PSQL[@]}" -1 "${args[@]}"
  echo "schema: already installed, updates applied"
else
  # One transaction: a failure leaves the database empty, not half built.
  args=()
  for f in "$DIR"/schema/*.sql; do args+=(-f "$f"); done
  "${PSQL[@]}" -1 "${args[@]}"
  echo "schema: installed"
fi

if [[ "${1:-}" == "--demo" ]]; then
  "${PSQL[@]}" -1 -f "$DIR/seed-demo.sql"
  echo "demo data: loaded"
fi
