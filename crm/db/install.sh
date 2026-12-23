#!/usr/bin/env bash
# Install the CRM schema into an EMPTY PostgreSQL 16+ database.
# Usage: CRM_DATABASE_URL=postgresql://user:pass@host:5432/crm db/install.sh [--demo]
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${CRM_DATABASE_URL:?set CRM_DATABASE_URL to the target database}"
PSQL=("${PSQL_BIN:-psql}" "$CRM_DATABASE_URL" -X -q -v ON_ERROR_STOP=1)

if [[ "$("${PSQL[@]}" -At -c "select to_regclass('public.crm_people') is not null")" == "t" ]]; then
  echo "schema: already installed, nothing to do"
else
  # One transaction: a failure leaves the database empty, not half built.
  args=()
  for f in "$DIR"/schema/0*.sql; do args+=(-f "$f"); done
  "${PSQL[@]}" -1 "${args[@]}"
  echo "schema: installed"
fi

if [[ "${1:-}" == "--demo" ]]; then
  "${PSQL[@]}" -1 -f "$DIR/seed-demo.sql"
  echo "demo data: loaded"
fi
