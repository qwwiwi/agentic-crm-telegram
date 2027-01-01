#!/usr/bin/env bash
# The demo of README.md, «Показать за пять минут»: invented people, the API and a config for the agent.
# Everything is new and temporary: a PostgreSQL of its own in a new folder. Your databases are never
# touched. Any error stops it; Ctrl+C or an error deletes that folder and nothing else.
#   PG_BIN=/path/to/postgresql/bin   when the programs of PostgreSQL 16+ are not found by themselves
set -euo pipefail

export LC_ALL=C
# A terminal with the settings of a real CRM loaded (.env): none of them may reach the demo.
unset "${!CRM_@}"
CRM="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/pg.sh
. "$CRM/scripts/pg.sh"
need_programs

API_PID=""
TMP="$(new_folder crm-demo)"
export TMPDIR="$TMP"   # uv leaves a lock file in it
cleanup() {
  local rc=$?
  if [[ -n "$API_PID" ]]; then kill "$API_PID" 2>/dev/null || true; wait "$API_PID" 2>/dev/null || true; fi
  stop_pg "$TMP"
  rm -rf "$TMP"
  if [[ "$rc" == 130 ]]; then echo "Демо остановлено, всё временное удалено."
  else echo "Демо не запустилось или прервалось (код $rc), всё временное удалено." >&2; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

echo "== пакеты"
uv venv -q --python 3.12 "$TMP/api"
uv pip install -q --python "$TMP/api/bin/python" -r "$CRM/api/requirements.txt"
UV_PROJECT_ENVIRONMENT="$TMP/mcp" uv sync -q --frozen --python 3.12 --project "$CRM/mcp"

echo "== временная база с вымышленными людьми"
start_pg "$TMP"
PSQL_BIN="$PG/psql" "$CRM/db/install.sh" --demo

echo "== сервер"
PORT="$("$TMP/api/bin/python" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
URL="http://127.0.0.1:$PORT"
# Writes the config of the agent with a new key and prints only the digest of the key.
DIGEST="$(umask 077; "$TMP/api/bin/python" - "$TMP" "$CRM" "$URL" <<'PY'
import hashlib, json, secrets, sys
from pathlib import Path

folder, crm, url = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
key = "crmkey_" + secrets.token_urlsafe(32)
server = {"command": str(folder / "mcp/bin/python"), "args": ["-m", "crm_mcp"],
          "env": {"CRM_URL": url, "CRM_KEY": key, "PYTHONPATH": str(crm / "mcp"), "PYTHONDONTWRITEBYTECODE": "1",
                  "CRM_CONTENT_MAP": str(crm / "content/content-map.example.json")}}
(folder / "mcp.json").write_text(json.dumps({"mcpServers": {"crm-demo": server}}, ensure_ascii=False), encoding="utf-8")
print(hashlib.sha256(key.encode()).hexdigest())
PY
)"
(
  cd "$CRM/api"
  CRM_KEYS="demo-agent:$DIGEST:crm:read|crm:write|crm:contact" FOUNDER_TG_ID=900000001 PYTHONDONTWRITEBYTECODE=1 \
    exec "$TMP/api/bin/python" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
) >"$TMP/api.log" 2>&1 </dev/null &
API_PID=$!
wait_for_api "$URL" "$API_PID" "$TMP/api.log"

cat <<TEXT

Демо готово. Это окно не закрывайте. Откройте второе и выполните:

  claude --mcp-config '$TMP/mcp.json'

Закончить: выйдите из Claude Code и нажмите здесь Ctrl+C, всё временное удалится.
TEXT
wait "$API_PID"
