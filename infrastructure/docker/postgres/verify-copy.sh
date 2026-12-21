#!/bin/sh
# The restore drill (verify-backup.sh) on a copy: for backup files the postgres user cannot
# read where they are, such as an operator's download (their own uid, mode 0600, in a 0700
# folder). Run as root in a one-off container of the postgres image, the files mounted
# read-only (scripts/aws/restore-drill.sh):
#
#   docker run --rm --user 0 --network none --cap-drop ALL --cap-add DAC_OVERRIDE \
#     --cap-add CHOWN --cap-add SETUID --cap-add SETGID -v <folder>:/in:ro \
#     -v <scripts>:/scripts:ro postgres:17-alpine sh /scripts/verify-copy.sh /in/<db>-<stamp>
#
# Root reads the three files (DAC_OVERRIDE; nothing is changed where they are), copies them
# into a folder of postgres's own inside the container (CHOWN), and runs verify-backup.sh
# there as postgres (gosu: SETUID, SETGID). The copy and its marker go with the container.
set -eu

SOURCE="${1:?usage: verify-copy.sh <folder>/<db>-<stamp>}"
NAME="$(basename "$SOURCE")"
WORK="${VERIFY_COPY_DIR:-/var/lib/postgresql/drill}"
umask 077  # the copies are created 0600 (no chmod after the chown: no CAP_FOWNER needed)
mkdir "$WORK"
chown postgres:postgres "$WORK"
for suffix in dump manifest sha256; do
  [ -f "$SOURCE.$suffix" ] || { echo "verify-copy: $SOURCE.$suffix is missing" >&2; exit 1; }
  cp "$SOURCE.$suffix" "$WORK/$NAME.$suffix"
  chown postgres:postgres "$WORK/$NAME.$suffix"
done
exec gosu postgres sh "$(dirname "$0")/verify-backup.sh" "$WORK/$NAME"
