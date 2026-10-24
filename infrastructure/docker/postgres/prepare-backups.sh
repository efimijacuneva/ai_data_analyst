#!/bin/sh
# Prepare a backups folder for backup.sh, the restore drill and the uploader, as root, in a
# one-off container of the postgres image (the production `prepare-backups` tool service):
#
#   prepare-backups.sh /backups
#
# The folder and everything in it end up owned by postgres (uid/gid 70 in the alpine image),
# the folder 0750 and its files 0640: backup.sh and verify-backup.sh run as postgres and write
# there; the uploader reads through group 70 (group_add) and cannot write; nobody else can
# read. A new Docker volume starts as root's, 0755. Running it again changes nothing. Root
# needs CHOWN, FOWNER and DAC_READ_SEARCH (to list the folder once it is postgres's 0750).
set -eu

TARGET="${1:?usage: prepare-backups.sh <folder>}"
OWNER="${BACKUP_OWNER:-70:70}"
[ -d "$TARGET" ] || { echo "prepare-backups: $TARGET is not a folder" >&2; exit 1; }
chown "$OWNER" "$TARGET"
chmod 0750 "$TARGET"
# Files written before (by an older version, as root): the same owner and modes.
find "$TARGET" -mindepth 1 -maxdepth 1 -type f ! -user "${OWNER%%:*}" -exec chown "$OWNER" {} +
find "$TARGET" -mindepth 1 -maxdepth 1 -type f -perm /0137 -exec chmod 0640 {} +
echo "prepared $TARGET: owner $OWNER, 0750, files 0640"
