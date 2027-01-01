#!/usr/bin/env bash
# Start the demo (afresh): by hand after a build and nightly from cron. The database is in memory,
# so down and up seed it again and the dates of the invented people are counted from now.
# It touches only the project crm-demo of this very folder on the local Docker: settings of the
# caller's shell never choose another one.
set -euo pipefail

unset COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_PROFILES COMPOSE_ENV_FILES COMPOSE_PATH_SEPARATOR \
  DOCKER_HOST DOCKER_CONTEXT
# The shell wins over --env-file, so the names of .env must not come from it.
unset "${!CRM_@}"

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT="crm-demo"
FILE="$DIR/docker-compose.yml"
ENV_FILE="$DIR/.env"
for file in "$FILE" "$ENV_FILE"; do
  if [[ ! -f "$file" ]]; then
    echo "reset: no $file" >&2
    exit 1
  fi
done
DOCKER=(docker --context default)
COMPOSE=("${DOCKER[@]}" compose --project-directory "$DIR" --env-file "$ENV_FILE" -f "$FILE" -p "$PROJECT")

# `down` removes every container with the label of the project: each must come from this file.
found="$("${DOCKER[@]}" ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
for id in $found; do
  label="$("${DOCKER[@]}" inspect --format \
    '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$id")"
  if [[ "$label" != "$PROJECT|$FILE" ]]; then
    echo "reset: container $id is not of $FILE (its labels: $label); nothing was stopped" >&2
    exit 1
  fi
done

echo "reset: stopping"
"${COMPOSE[@]}" down
echo "reset: starting"
if ! "${COMPOSE[@]}" up -d --wait --wait-timeout 180; then
  echo "reset: FAILED, the demo is down or not healthy" >&2
  "${COMPOSE[@]}" ps -a >&2 || true
  exit 1
fi
echo "reset: done"
