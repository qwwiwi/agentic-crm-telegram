#!/usr/bin/env bash
# Run by the postgres image on an empty data folder (docker-compose.yml): the schema and the
# invented people of db/seed-demo.sql, over the local socket. Dates are counted from now.
set -euo pipefail

DB_DIR="${CRM_DB_DIR:-/db}"
if [[ ! -f "$DB_DIR/install.sh" ]]; then
  echo "db-init: no $DB_DIR/install.sh, is crm/db mounted?" >&2
  exit 1
fi
echo "db-init: schema and demo data"
CRM_DATABASE_URL="dbname=${POSTGRES_DB} user=${POSTGRES_USER}" bash "$DB_DIR/install.sh" --demo
