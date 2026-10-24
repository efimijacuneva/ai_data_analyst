#!/bin/sh
# The backup bucket's enforcement, checked for real as the instance role (bin/backup_policy_check.py).
# Run by the ada-ops document (Action=backup-policy-check) at the pre-flight, before A0-A9.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
require_host
TAG="$(release_get current)"
valid_tag "$TAG" || die "no release is running"
# shellcheck disable=SC1091
. "$ADA_RUN/config.env"
compose_for "$TAG" --profile tools run --rm --entrypoint python backup \
  /opt/ada/bin/backup_policy_check.py --bucket "$ADA_BACKUP_BUCKET"
