#!/bin/sh
# Check that a backup restores (docs/database.md), in a throwaway server of its own. Run it
# in a one-off container of the postgres image with the backup folder mounted, never in the
# live server's container:
#
#   docker run --rm --user postgres -v <backups>:/backups -v <scripts>:/scripts:ro \
#     postgres:17-alpine sh /scripts/verify-backup.sh /backups/ada-<name>
#
# 1. the checksums list exactly the dump and its manifest, and both match (backup.sh wrote
#    them);
# 2. a private server starts in a temporary directory (no TCP; its socket is in that
#    directory), with the roles the dump refers to;
# 3. pg_restore --single-transaction --exit-on-error restores the whole dump or nothing;
# 4. every table in the manifest exists with exactly the rows counted in the backup's
#    snapshot, and there is no other table.
# 5. the checksums still match at the end (nothing changed the files meanwhile).
# Then <backup>.verified is written next to it, holding the checksum of the <backup>.sha256
# it verified (and the time): retention (backup.sh) always keeps the newest backup whose
# marker matches its files, and restore.sh reports it. The server and its directory are
# removed at the end.
set -eu

BACKUP="${1:?usage: verify-backup.sh <folder>/<db>-<stamp>}"
FOLDER="$(dirname "$BACKUP")"
NAME="$(basename "$BACKUP")"
TAB="$(printf '\t')"
cd "$FOLDER"
[ -f "$NAME.sha256" ] && [ -f "$NAME.manifest" ] \
  || { echo "verify: $NAME has no .sha256 or no .manifest (not a backup.sh backup)" >&2; exit 1; }
[ "$(sed 's/^[0-9a-f]\{64\}  //' "$NAME.sha256" | sort | tr '\n' ' ')" \
  = "$NAME.dump $NAME.manifest " ] \
  || { echo "verify: $NAME.sha256 does not list exactly the dump and the manifest" >&2; exit 1; }
sha256sum -c "$NAME.sha256" > /dev/null \
  || { echo "verify: the checksums of $NAME do not match" >&2; exit 1; }
SUMS="$(sha256sum < "$NAME.sha256" | cut -d ' ' -f 1)"

DATA="$(mktemp -d)"
trap 'pg_ctl --pgdata "$DATA/db" --mode immediate stop > /dev/null 2>&1 || true; rm -rf "$DATA"' EXIT
initdb --pgdata "$DATA/db" --username verify --auth trust --data-checksums \
  > "$DATA/initdb.log" 2>&1 || { cat "$DATA/initdb.log" >&2; exit 1; }
pg_ctl --pgdata "$DATA/db" --log "$DATA/server.log" --wait --silent \
  --options "-c listen_addresses='' -c unix_socket_directories='$DATA' -c fsync=off" start
run() { psql --host "$DATA" --username verify --no-psqlrc -v ON_ERROR_STOP=1 -qtA "$@"; }

run --dbname postgres <<'SQL'
CREATE ROLE ada_migrator;
CREATE ROLE ada_app;
CREATE ROLE ada_mlflow;
CREATE DATABASE restored;
SQL
pg_restore --host "$DATA" --username verify --dbname restored --no-owner \
  --single-transaction --exit-on-error "$NAME.dump"

tables=0
rows_total=0
while IFS="$TAB" read -r table rows; do
  actual="$(run --dbname restored -v schema="${table%%.*}" -v name="${table#*.}" <<'SQL'
SELECT count(*) FROM :"schema".:"name";
SQL
)"
  [ "$actual" = "$rows" ] \
    || { echo "verify: $table has $actual rows; the backup counted $rows" >&2; exit 1; }
  tables=$((tables + 1))
  rows_total=$((rows_total + rows))
done < "$NAME.manifest"
present="$(run --dbname restored <<'SQL'
SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_%';
SQL
)"
[ "$present" = "$tables" ] \
  || { echo "verify: the restore has $present tables; the manifest lists $tables" >&2; exit 1; }

sha256sum -c "$NAME.sha256" > /dev/null \
  && [ "$(sha256sum < "$NAME.sha256" | cut -d ' ' -f 1)" = "$SUMS" ] \
  || { echo "verify: the files of $NAME changed during the check; not marked verified" >&2
       exit 1; }
printf '%s %s\n' "$SUMS" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$NAME.verified.partial"
mv "$NAME.verified.partial" "$NAME.verified"
echo "verified $FOLDER/$NAME: $tables tables, $rows_total rows"
