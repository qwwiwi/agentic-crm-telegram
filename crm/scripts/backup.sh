#!/usr/bin/env bash
# A copy of the CRM database before an update: outside the repository, readable by you only.
#   scripts/backup.sh --docker   the database of docker compose
#   scripts/backup.sh            the database of CRM_DATABASE_URL
# CRM_BACKUP_DIR names another folder, by default ~/crm-backups. How to restore: scripts/restore.sh.
# Every run makes a closed folder of its own in there: no older copy and no rights are ever changed.
# The copy gets its name only after PostgreSQL wrote it to the end and can read it back.
set -euo pipefail
umask 077

die() { echo "backup: $*" >&2; exit 1; }

CRM="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
case "${1:-}" in
  --docker)
    cd "$CRM"
    dump() { docker compose exec -T db pg_dump -U crm -d crm -Fc </dev/null; }
    read_back() { docker compose exec -T db pg_restore --list; } ;;
  "")
    [[ -n "${CRM_DATABASE_URL:-}" ]] || die "задайте CRM_DATABASE_URL или запустите с --docker"
    dump() { pg_dump -Fc "$CRM_DATABASE_URL"; }
    read_back() { pg_restore --list; } ;;
  *) die "неизвестный ключ: $1 (бывает только --docker)" ;;
esac

DIR="${CRM_BACKUP_DIR:-$HOME/crm-backups}"
[[ "$DIR" == /* ]] || die "CRM_BACKUP_DIR: нужен полный путь"
# The real path, without links and "..", also when a part of it does not exist yet.
DIR="$(python3 -I -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).resolve())' "$DIR")" \
  || die "не удалось разобрать путь к папке (нужен python3)"
# Compare folders, not their names: macOS does not tell Crm from crm.
above="$DIR"
while true; do
  if [[ "$above" -ef "$CRM/.." ]]; then
    die "папка внутри репозитория, он публичный: выберите другую в CRM_BACKUP_DIR"
  fi
  [[ "$above" != / ]] || break
  above="$(dirname "$above")"
done
mkdir -p "$DIR"

RUN="$(mktemp -d "$DIR/crm-$(date +%Y%m%d-%H%M%S).XXXXXX")"
trap 'rm -f "$RUN/unfinished"; rmdir "$RUN" 2>/dev/null || true' EXIT
trap 'exit 130' INT TERM HUP
dump >"$RUN/unfinished" || die "PostgreSQL не отдал копию, причина выше"
read_back <"$RUN/unfinished" >/dev/null || die "копия не читается"
mv "$RUN/unfinished" "$RUN/crm.dump"
echo "Копия готова: $RUN/crm.dump"
echo "В ней переписка людей: храните её как пароль."
