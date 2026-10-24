#!/bin/sh
# Back up both databases off the server (docs/database.md, docs/aws.md). Run daily by
# ada-backup.timer and by deploy.sh before every switch.
#
#   ada-backup.sh [--dry-run]
#
# 1. backup.sh in the postgres container: dump, row-count manifest and checksums per database
#    (unique names, one backup at a time);
# 2. verify-backup.sh in a throwaway server per backup (the `verify` tool service): it must
#    restore and match every count, or nothing is uploaded;
# 3. backup_to_s3.py uploads each backup's files with If-None-Match (the bucket refuses any
#    other write) and SHA-256 checksums that S3 checks.
# Succeeds only if all three do: `ada-event backup_succeeded` (the alarm waits for one a day)
# or `ada-event backup_failed`, and the time of the last success in the state directory.
#
# Files and users: the backups volume belongs to postgres (prepare-backups, run first, changes
# nothing when it is in place); backup.sh runs as postgres, the drill as postgres, the uploader
# as uid 10001 with group 70 (read only). Run by the timer, it takes the deployment lock (a
# switch takes its own backup); run by deploy.sh, it runs under deploy.sh's.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) ADA_DRY_RUN=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
require_host
lock_exclusive 600 || die "a deployment held the lock for ten minutes: no backup now"
if journal_exists; then
  die "an interrupted switch: recover it first (deploy.sh --mode recover)"
fi
TAG="$(release_get current)"
valid_tag "$TAG" || die "no release is running"
# shellcheck disable=SC1091
. "$ADA_RUN/config.env"
: "${ADA_BACKUP_BUCKET:?ADA_BACKUP_BUCKET missing in config.env}"

failed() {
  event backup_failed "step=$1"
  die "backup failed at: $1"
}

if [ "$ADA_DRY_RUN" = 1 ]; then
  say "(dry run) would back up, verify and upload to s3://$ADA_BACKUP_BUCKET/postgres/"
  exit 0
fi

compose_for "$TAG" --profile tools run --rm prepare-backups > /dev/null || failed "backups volume"
output="$(compose_for "$TAG" exec -T -u postgres postgres sh /scripts/backup.sh /backups)" || failed dump
names="$(printf '%s\n' "$output" | sed -n 's|^backup /backups/\([^ ]*\)\.dump .*|\1|p')"
[ -n "$names" ] || failed "dump (no backup was reported)"

for name in $names; do
  compose_for "$TAG" --profile tools run --rm verify "/backups/$name" > /dev/null \
    || failed "verify $name"
done

set --  # the backups' paths, one argument each (names never hold spaces: backup.sh makes them)
for name in $names; do
  set -- "$@" "/backups/$name"
done
compose_for "$TAG" --profile tools run --rm backup --bucket "$ADA_BACKUP_BUCKET" "$@" \
  || failed upload

list="$(printf '%s\n' "$names" | tr '\n' ' ')"
state_set last_backup_ok "$(date -u +%Y-%m-%dT%H:%M:%SZ) $list"
event backup_succeeded "backups=$(printf '%s\n' "$names" | tr '\n' ',')"
say "backed up, verified and uploaded: $list"
