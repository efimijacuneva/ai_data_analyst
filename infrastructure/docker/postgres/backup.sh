#!/bin/sh
# Back up the application and MLflow databases (docs/database.md), inside the postgres
# container, as the postgres user (on the AWS host: prepare-backups first, docs/aws.md), with
# the database superuser over the local socket:
#
#   docker compose exec -u postgres postgres sh /scripts/backup.sh /backups
#
# Per database, three files with one name, written under temporary names and renamed once
# checked; the checksum file comes last, so a backup is complete only when it exists:
#
#   <db>-<stamp>-<random>.dump      pg_dump, custom format
#   <db>-<stamp>-<random>.manifest  every table and its row count, counted in the dump's
#                                   own snapshot
#   <db>-<stamp>-<random>.sha256    the checksums of both
#
# The stamp is the UTC time to the second and <random> six hex digits, so two backups never
# share a name. One backup runs at a time per folder (a lock; a second one refuses and
# changes nothing). Checked here: pg_dump and the counts succeeded, and the dump reads from
# end to end and holds the data of every table in the manifest. verify-backup.sh restores a
# backup in a throwaway server and compares every count; a backup it passed gets
# <name>.verified, holding the checksum of the <name>.sha256 it verified: a marker that does
# not match its backup's files (stale, copied, or from an older version) counts for nothing.
#
# Retention, per database: complete backups older than BACKUP_KEEP_DAYS (default 14) are
# removed, except the newest BACKUP_KEEP_MIN (default 3) and the newest verified one, which
# are always kept, so backups that keep failing never empty the folder. Backups named by an
# older backup.sh (<db>-<stamp>, no random part) are kept and removed by the same rules.
# Leftovers of a backup that failed half-way (*.partial) go after a day. Nothing else is
# touched. Copying the folder off the server (S3) is a separate step (docs/aws.md).
set -eu
# Run as postgres (`exec -u postgres`): files 0640, readable by the uploader's group only
# (prepare-backups.sh sets up the folder).
umask 027

TARGET="${1:?usage: backup.sh <folder>}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
KEEP_MIN="${BACKUP_KEEP_MIN:-3}"
[ "$KEEP_MIN" -ge 1 ] || { echo "backup: BACKUP_KEEP_MIN must be at least 1" >&2; exit 2; }
STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$(od -An -N3 -tx1 /dev/urandom | tr -d ' \n')"
# A backup's name without its database: this version's, or an older backup.sh's.
NAMED='[0-9]\{8\}T[0-9]\{6\}Z\(-[0-9a-f]\{6\}\)\{0,1\}'
TAB="$(printf '\t')"
WORK="$(mktemp -d)"
SESSION=""
trap '[ -z "$SESSION" ] || kill "$SESSION" 2>/dev/null || true; rm -rf "$WORK"' EXIT
mkdir -p "$TARGET"
# One backup at a time in a folder (another one's retention could race it). The lock goes
# with this process, however it ends.
exec 9> "$TARGET/.backup.lock"
flock -n 9 || { echo "backup: another backup is running in $TARGET; nothing was done" >&2; exit 1; }

# One line per table, "schema.table<TAB>rows": the statements are generated, then run by
# \gexec, inside the transaction that holds the dump's snapshot.
cat > "$WORK/counts.sql" <<'SQL'
SELECT format('SELECT %L || chr(9) || count(*) FROM %I.%I',
              n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\_%'
ORDER BY n.nspname, c.relname
\gexec
SQL

backup_one() {
  DB="$1"
  NAME="$DB-$STAMP"
  for x in dump manifest sha256; do
    [ ! -e "$TARGET/$NAME.$x" ] || { echo "backup: $TARGET/$NAME.$x exists already" >&2; exit 1; }
  done
  rm -f "$WORK/in" "$WORK/out" "$WORK/snapshot"
  mkfifo "$WORK/in"
  # One session holds a snapshot open while pg_dump and the counts both read exactly it.
  psql -qAtX -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$DB" \
    < "$WORK/in" > "$WORK/out" &
  SESSION=$!
  exec 3> "$WORK/in"
  printf '%s\n' 'BEGIN ISOLATION LEVEL REPEATABLE READ, READ ONLY;' \
    "SELECT pg_export_snapshot() \\g $WORK/snapshot" >&3
  waited=0
  while [ ! -s "$WORK/snapshot" ]; do
    kill -0 "$SESSION" 2>/dev/null || { echo "backup: $DB: the session ended" >&2; exit 1; }
    waited=$((waited + 1))
    [ "$waited" -le 300 ] || { echo "backup: $DB: no snapshot after 30 s" >&2; exit 1; }
    sleep 0.1
  done
  pg_dump --username "$POSTGRES_USER" --dbname "$DB" --format custom --no-owner \
    --snapshot "$(cat "$WORK/snapshot")" --file "$TARGET/$NAME.dump.partial"
  printf '%s\n' "\\i $WORK/counts.sql" 'COMMIT;' >&3
  exec 3>&-
  wait "$SESSION"  # a failed count fails the backup
  SESSION=""
  cp "$WORK/out" "$TARGET/$NAME.manifest.partial"

  pg_restore --list "$TARGET/$NAME.dump.partial" > "$WORK/list"  # readable end to end
  # shellcheck disable=SC2034  # rows: the manifest's second field, read to split the line
  while IFS="$TAB" read -r table rows; do
    grep -Eq "TABLE DATA ${table%%.*} ${table#*.}( |\$)" "$WORK/list" \
      || { echo "backup: $NAME.dump holds no data for $table" >&2; exit 1; }
  done < "$WORK/out"

  dump_sum="$(sha256sum < "$TARGET/$NAME.dump.partial" | cut -d ' ' -f 1)"
  manifest_sum="$(sha256sum < "$TARGET/$NAME.manifest.partial" | cut -d ' ' -f 1)"
  printf '%s  %s\n%s  %s\n' "$dump_sum" "$NAME.dump" "$manifest_sum" "$NAME.manifest" \
    > "$TARGET/$NAME.sha256.partial"
  mv "$TARGET/$NAME.dump.partial" "$TARGET/$NAME.dump"
  mv "$TARGET/$NAME.manifest.partial" "$TARGET/$NAME.manifest"
  mv "$TARGET/$NAME.sha256.partial" "$TARGET/$NAME.sha256"
  echo "backup $TARGET/$NAME.dump ($(wc -c < "$TARGET/$NAME.dump") bytes," \
    "$(wc -l < "$TARGET/$NAME.manifest") tables)"
}

# Whether verify-backup.sh passed exactly these files: its marker holds their .sha256's sum.
is_verified() {
  [ -f "$TARGET/$1.verified" ] || return 1
  [ "$(cut -d ' ' -f 1 < "$TARGET/$1.verified")" \
    = "$(sha256sum < "$TARGET/$1.sha256" | cut -d ' ' -f 1)" ]
}

prune() {
  DB="$1"
  # Complete backups of this database, newest first (the time stamp sorts by time).
  # shellcheck disable=SC2012  # backup names are [a-z0-9TZ-] only (this script makes them)
  complete="$(ls -1 "$TARGET" | sed -n "s/^\($DB-$NAMED\)\.sha256\$/\1/p" | sort -r)"
  verified=""
  for name in $complete; do
    if is_verified "$name"; then
      verified="$name"
      break
    fi
    [ ! -f "$TARGET/$name.verified" ] \
      || echo "backup: $name.verified does not match its backup: not counted as verified" >&2
  done
  position=0
  for name in $complete; do
    position=$((position + 1))
    [ "$position" -gt "$KEEP_MIN" ] || continue
    [ "$name" != "$verified" ] || continue
    if [ -n "$(find "$TARGET/$name.sha256" -mtime "+$KEEP_DAYS")" ]; then
      rm -f "$TARGET/$name.dump" "$TARGET/$name.manifest" "$TARGET/$name.sha256" \
        "$TARGET/$name.verified"
      echo "removed $TARGET/$name (older than $KEEP_DAYS days)"
    fi
  done
  find "$TARGET" -maxdepth 1 -name "$DB-*.partial" -mtime +1 -print -delete
}

for DB in "${ADA_DATABASE:-ada}" "${ADA_MLFLOW_DATABASE:-mlflow}"; do
  backup_one "$DB"
done
for DB in "${ADA_DATABASE:-ada}" "${ADA_MLFLOW_DATABASE:-mlflow}"; do
  prune "$DB"
done
