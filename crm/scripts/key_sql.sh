#!/usr/bin/env bash
# Print the SQL that stores (or rotates) one key of the CRM key registry crm_api_keys
# from its sha256 DIGEST read on stdin. The key itself never reaches this script, the
# database, argv or a log. Talks to no database: pipe the output into psql.
#
#   key_sql.sh add NAME SCOPE[,SCOPE...] [NOTE]   < digest
#   key_sql.sh rotate NAME                        < digest
#
# add     a new row (fails in the DB when NAME exists: use rotate);
# rotate  the same NAME gets the new digest (permits, idempotency records and
#         audit rows stay with the name); revoked_at / expires_at are untouched.
#
# The whole procedure, from making a key to storing it: crm/README.md.
set -euo pipefail

# = app.crm_keys.SCOPES (tests/test_key_sql.py keeps them equal).
SCOPES=(crm:read crm:write crm:contact crm:founder crm:lookup
        agent:dm-archive:write agent:dm-archive:read agent:dm-events:write
        agent:notes:write)

die() {
  echo "key_sql: $*" >&2
  exit 2
}

mode="${1:-}"
name="${2:-}"
if [[ "$mode" != "add" && "$mode" != "rotate" ]]; then
  die "usage: add NAME SCOPES [NOTE] | rotate NAME (the digest on stdin)"
fi
# = the name check of crm_api_keys.
[[ "$name" =~ ^[a-z0-9][a-z0-9_.-]{0,39}$ ]] || die "NAME must match ^[a-z0-9][a-z0-9_.-]{0,39}\$"

digest=""
IFS= read -r digest || true
digest="$(tr -d '[:space:]' <<<"$digest" | tr 'A-F' 'a-f')"
[[ "$digest" != crmkey_* ]] || die "stdin must be the sha256 digest of the key, not the key"
[[ "$digest" =~ ^[0-9a-f]{64}$ ]] || die "stdin must be one sha256 hex digest (64 hex chars)"

if [[ "$mode" == "rotate" ]]; then
  [[ $# -eq 2 ]] || die "rotate takes NAME only"
  cat <<SQL
begin;
do \$\$
begin
  update public.crm_api_keys set key_sha256 = '${digest}' where name = '${name}';
  if not found then
    raise exception 'no crm_api_keys row named ${name}';
  end if;
end
\$\$;
commit;
SQL
  exit 0
fi

[[ $# -le 4 ]] || die "add takes NAME SCOPES [NOTE]"
raw_scopes="${3:-}"
note="${4:-}"
[[ -n "$raw_scopes" ]] || die "SCOPES: one or more of ${SCOPES[*]}, comma-separated"
IFS=',' read -r -a wanted <<<"$raw_scopes"
array=""
for s in "${wanted[@]}"; do
  ok=0
  for known in "${SCOPES[@]}"; do
    if [[ "$s" == "$known" ]]; then
      ok=1
    fi
  done
  [[ "$ok" -eq 1 ]] || die "unknown scope: $s"
  array+="${array:+, }'$s'"
done
note_sql="null"
if [[ -n "$note" ]]; then
  [[ "$note" =~ ^[A-Za-z0-9\ _.,:/-]{1,200}$ ]] \
    || die "NOTE: 1-200 chars of letters, digits, space and _ . , : / -"
  note_sql="'$note'"
fi

cat <<SQL
begin;
insert into public.crm_api_keys (name, key_sha256, scopes, note)
values ('${name}', '${digest}', array[${array}]::text[], ${note_sql});
commit;
SQL
