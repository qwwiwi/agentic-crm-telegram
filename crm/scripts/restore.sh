#!/usr/bin/env bash
# Put a copy made by scripts/backup.sh into a NEW database. The working one is never touched.
#   scripts/restore.sh --docker FILE   next to the database of docker compose
#   scripts/restore.sh FILE            on the server of CRM_DATABASE_URL
# The name of the new database is made here. It is filled only when this run created it, all or nothing.
set -euo pipefail

die() { echo "restore: $*" >&2; exit 1; }

DOCKER=""
if [[ "${1:-}" == "--docker" ]]; then DOCKER=1; shift; fi
[[ $# -eq 1 && -f "$1" ]] || die "назовите файл копии: scripts/restore.sh [--docker] ПУТЬ/crm.dump"
FILE="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
NAME="crm_restored_$(date +%Y%m%d_%H%M%S)_$$"
OPTIONS=(--no-owner --single-transaction --exit-on-error)

if [[ -n "$DOCKER" ]]; then
  cd "$(dirname "${BASH_SOURCE[0]}")/.."
  create() { docker compose exec -T db createdb -U crm "$NAME" </dev/null; }
  fill() { docker compose exec -T db pg_restore -U crm -d "$NAME" "${OPTIONS[@]}" <"$FILE"; }
else
  [[ -n "${CRM_DATABASE_URL:-}" ]] || die "задайте CRM_DATABASE_URL или запустите с --docker"
  # The same server and user, another database: the last dbname wins.
  case "$CRM_DATABASE_URL" in
    postgres://*\?*|postgresql://*\?*) TARGET="$CRM_DATABASE_URL&dbname=$NAME" ;;
    postgres://*|postgresql://*) TARGET="$CRM_DATABASE_URL?dbname=$NAME" ;;
    *) TARGET="$CRM_DATABASE_URL dbname=$NAME" ;;
  esac
  create() { createdb --maintenance-db="$CRM_DATABASE_URL" "$NAME"; }
  fill() { pg_restore -d "$TARGET" "${OPTIONS[@]}" "$FILE"; }
fi

create || die "новая база не создана, ничего не изменилось"
fill || die "копия не развернулась, причина выше; новая база $NAME осталась пустой, рабочая не тронута"
echo "Копия развёрнута в новую базу: $NAME"
echo "Рабочая база не тронута."
