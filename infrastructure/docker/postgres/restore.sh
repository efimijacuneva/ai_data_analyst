#!/bin/sh
# Restore a backup into a NEW database (docs/database.md), inside the postgres container:
#
#   docker compose exec postgres sh /scripts/restore.sh /backups/ada-<name>.dump ada_restored app
#   docker compose exec postgres sh /scripts/restore.sh /backups/mlflow-<name>.dump mlflow_restored mlflow
#
# It refuses a database that already exists, so a live database is never overwritten:
# restore next to it, check it, then switch over deliberately. Until the restore is complete
# and checked, only the superuser can connect to the new database:
#
# 1. backup.sh's <name>.sha256 and <name>.manifest must be next to the dump, the checksums
#    must list exactly the dump and the manifest, and both must match. A backup without them
#    (an older backup.sh, or a copied dump) is refused unless --allow-unverified comes
#    first; even then, checksums that are present and do not match are refused. Whether
#    verify-backup.sh passed this backup is reported (a <name>.verified that does not match
#    its files is ignored);
# 2. the database is created closed: no CONNECT for PUBLIC, the application or the owner;
# 3. pg_restore --single-transaction --exit-on-error restores everything or nothing;
# 4. every table of the manifest (<stamp>.manifest) has exactly its counted rows;
# 5. only then do the owner and (app) ada_app get CONNECT, the same as
#    production/01-roles-and-databases.sh gives it. Everything inside the database (schema,
#    table and default privileges) comes from the dump exactly as it was backed up.
#
# A failure leaves the new database closed to the application (empty, if pg_restore failed)
# and says how to drop it; nothing is ever dropped by this script.
set -eu

USAGE="usage: restore.sh [--allow-unverified] <dump file> <new database> <app|mlflow>"
UNVERIFIED=refuse
if [ "${1:-}" = "--allow-unverified" ]; then
  UNVERIFIED=allow
  shift
fi
DUMP="${1:?$USAGE}"
NEW_DB="${2:?$USAGE}"
KIND="${3:?$USAGE}"
case "$KIND" in
  app) OWNER=ada_migrator ;;
  mlflow) OWNER=ada_mlflow ;;
  *) echo "the third argument is app or mlflow" >&2; exit 2 ;;
esac
BASE="${DUMP%.dump}"
NAME="$(basename "$BASE")"
TAB="$(printf '\t')"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

sum_of() { sha256sum < "$1" | cut -d ' ' -f 1; }
if [ -f "$BASE.sha256" ] || [ -f "$BASE.manifest" ]; then
  [ -f "$BASE.sha256" ] && [ -f "$BASE.manifest" ] \
    || { echo "restore: $NAME has a .sha256 or a .manifest but not both; nothing was restored" >&2
         exit 1; }
  listed="$(sed 's/^[0-9a-f]\{64\}  //' "$BASE.sha256" | sort | tr '\n' ' ')"
  [ "$listed" = "$NAME.dump $NAME.manifest " ] \
    || { echo "restore: $NAME.sha256 does not list exactly $NAME.dump and $NAME.manifest;" \
           "nothing was restored" >&2; exit 1; }
  (cd "$(dirname "$DUMP")" && sha256sum -c "$NAME.sha256" > /dev/null) \
    || { echo "restore: the checksums of $DUMP do not match; nothing was restored" >&2; exit 1; }
  # The counts are read from a copy whose checksum is checked again: a later change of the
  # file cannot change what is compared.
  cp "$BASE.manifest" "$WORK/manifest"
  grep -qx "$(sum_of "$WORK/manifest")  $NAME.manifest" "$BASE.sha256" \
    || { echo "restore: $NAME.manifest changed while it was read; nothing was restored" >&2
         exit 1; }
  if [ -f "$BASE.verified" ] && [ "$(cut -d ' ' -f 1 < "$BASE.verified")" = "$(sum_of "$BASE.sha256")" ]
  then
    echo "restore: $NAME passed verify-backup.sh ($(cut -d ' ' -f 2 < "$BASE.verified"))"
  elif [ -f "$BASE.verified" ]; then
    echo "restore: $NAME.verified does not match this backup's files: ignored" >&2
  else
    echo "restore: $NAME has not been through verify-backup.sh" >&2
  fi
elif [ "$UNVERIFIED" = allow ]; then
  echo "restore: WARNING: $NAME has no checksums and no manifest; restoring it unchecked," \
    "as --allow-unverified asks" >&2
else
  echo "restore: $NAME has no .sha256 and no .manifest next to it (an older backup.sh, or a" \
    "copied dump); nothing was restored. --allow-unverified restores it unchecked." >&2
  exit 1
fi

# psql substitutes variables in scripts read from stdin, never in -c commands.
EXISTS="$(psql --username "$POSTGRES_USER" --dbname postgres -tA -v db="$NEW_DB" <<'SQL'
SELECT 1 FROM pg_database WHERE datname = :'db';
SQL
)"
if [ "$EXISTS" = "1" ]; then
  echo "database '$NEW_DB' already exists; restore refuses to overwrite it" >&2
  exit 1
fi

fail() {
  echo "restore: $1. '$NEW_DB' stays closed to the application; drop it with" \
    "DROP DATABASE \"$NEW_DB\"; (as the superuser)" >&2
  exit 1
}

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v db="$NEW_DB" -v owner="$OWNER" <<'SQL'
CREATE DATABASE :"db" OWNER :"owner";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
REVOKE ALL ON DATABASE :"db" FROM :"owner";
SQL
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$NEW_DB" -v owner="$OWNER" <<'SQL'
ALTER SCHEMA public OWNER TO :"owner";
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL
pg_restore --username "$POSTGRES_USER" --dbname "$NEW_DB" --role "$OWNER" --no-owner \
  --single-transaction --exit-on-error "$DUMP" || fail "pg_restore failed; nothing was restored"

checked=0
if [ -f "$WORK/manifest" ]; then
  while IFS="$TAB" read -r table rows; do
    actual="$(psql --username "$POSTGRES_USER" --dbname "$NEW_DB" -tA -v ON_ERROR_STOP=1 \
      -v schema="${table%%.*}" -v name="${table#*.}" <<'SQL'
SELECT count(*) FROM :"schema".:"name";
SQL
)" || fail "$table is missing"
    [ "$actual" = "$rows" ] || fail "$table has $actual rows; the backup counted $rows"
    checked=$((checked + 1))
  done < "$WORK/manifest"
fi

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v db="$NEW_DB" -v owner="$OWNER" <<'SQL'
GRANT ALL ON DATABASE :"db" TO :"owner";
SQL
if [ "$KIND" = app ]; then
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres -v db="$NEW_DB" <<'SQL'
GRANT CONNECT ON DATABASE :"db" TO ada_app;
SQL
fi
echo "restored $DUMP into $NEW_DB ($checked tables checked against the manifest)"
