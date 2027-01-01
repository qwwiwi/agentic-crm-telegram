#!/usr/bin/env bash
# Run by the postgres image on an empty data folder (docker-compose.yml), over the local socket:
# the schema, the invented people of db/seed-demo.sql and the read-only role of the API
# (api-role.sql). Dates are counted from now.
set -euo pipefail

DB_DIR="${CRM_DB_DIR:-/db}"
ROLE_SQL="${CRM_DEMO_ROLE_SQL:-/crm-demo/api-role.sql}"
for file in "$DB_DIR/install.sh" "$ROLE_SQL"; do
  if [[ ! -f "$file" ]]; then
    echo "db-init: no $file, are crm/db and api-role.sql mounted?" >&2
    exit 1
  fi
done
: "${CRM_DEMO_API_PASSWORD:?set CRM_DEMO_API_PASSWORD in .env}"
CRM_DATABASE_URL="dbname=${POSTGRES_DB} user=${POSTGRES_USER}"
export CRM_DATABASE_URL
echo "db-init: schema and demo data"
bash "$DB_DIR/install.sh" --demo
echo "db-init: the read-only role of the API"
"${PSQL_BIN:-psql}" "$CRM_DATABASE_URL" -X -q -1 -v ON_ERROR_STOP=1 -f "$ROLE_SQL"
