#!/usr/bin/env bash
# Start the demo afresh, for a nightly cron: the database is in memory, so down and up seed it
# again and the dates of the invented people are counted from now.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
if [[ ! -f .env ]]; then
  echo "reset: no .env in $(pwd)" >&2
  exit 1
fi
echo "reset: stopping"
docker compose down
echo "reset: starting"
docker compose up -d --wait --wait-timeout 180
echo "reset: done"
