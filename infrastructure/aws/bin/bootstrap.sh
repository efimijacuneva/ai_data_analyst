#!/bin/sh
# The first deployment on a new host (docs/runbook.md, G2). Run by the ada-<environment>-deploy
# document in mode initial, after ada-install-bundle unpacked the release; every later switch
# is deploy.sh's. The host has only what the user data prepared (the IMDS guard, Docker,
# Compose, ada-install-bundle): this run establishes everything else itself, in this order,
# rather than relying on units that only a deployed release installs:
#
#   1. the lock, then the state: a host with a committed release is refused (deploy.sh); the
#      same release committed and healthy changes nothing
#   2. the IMDS guard must be in place (applied by Docker's unit before the daemon started)
#   3. settings and secrets from Parameter Store into /run/ada (fetch-secrets.sh, which refuses
#      missing or malformed parameters: scripts/aws/init-secrets.sh writes them)
#   4. the release's images, by digest; the backups volume prepared (prepare-backups)
#   5. PostgreSQL and Redis, then, once the final server answers over TCP (waited for: the
#      image's init server answers on its socket only), the database as production's init
#      script leaves it: its completion marker, the roles, owners, privileges and production.conf
#      in effect. Anything else (a volume an interrupted first start left) is refused, never dropped
#   6. admissions opened, migrations, the whole stack, verify.sh (the IMDS probes included)
#   7. only then the host's units (install-host.sh: secrets and stack at boot, the backup
#      timer), /opt/ada/current, and the committed state
#
#   bootstrap.sh --tag sha-<40 hex> [--dry-run]
#
# Journalled like a switch, and the journal is never overwritten: an unresolved first
# deployment (interrupted, or failed with a stop that failed) can be resumed by the same
# release only; every other deployment waits until `deploy.sh --mode recover` has stopped every
# container of the stack and reconciled it. A failure stops what this run started (volumes are
# kept) and commits nothing; only a stop that succeeded clears the journal.
#
# --dry-run lists what would happen; it still takes the deployment lock (/run/lock) and reads
# the state, Docker's container list and the release's files; it starts, stops, records and
# commits nothing.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) TAG="${2:-}"; shift 2 ;;
    --dry-run) ADA_DRY_RUN=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
require_host
valid_tag "$TAG" || die "the tag must be sha-<40 hex digits>"
lock_exclusive 0 || die "another deployment is running"

current="$(release_get current)"
if [ -n "$current" ]; then
  if [ "$current" = "$TAG" ] && ! journal_exists && healthy "$TAG"; then
    say "release $TAG is committed and healthy: nothing to do"
    exit 0
  fi
  die "release $current is committed on this host: switches are deploy.sh's (mode deploy, rollback or recover)"
fi
if journal_exists; then
  [ "$(journal_get mode)" = initial ] || die "an interrupted switch ($(journal_get mode)): run deploy.sh --mode recover first"
  # An unresolved first deployment: only its own release may resume it. Another one waits until
  # recover has stopped what it left and reconciled the journal (never overwritten here).
  if [ "$(journal_get to)" != "$TAG" ]; then
    die "an unresolved first deployment of $(journal_get to) (at $(journal_get step)): run mode recover (it stops what that one left), then the first deployment of $TAG"
  fi
fi
release_ready "$TAG"

# Stops every container of the stack (volumes are kept). Only once that succeeded is the journal
# cleared; a failed stop keeps it, and every deployment but this release's own waits for recover.
stop_and_reconcile() {  # step
  if stop_project; then
    journal_clear
    return 0
  fi
  journal_step "cleanup_failed_$1"
  event bootstrap_cleanup_failed "tag=$TAG" "step=$1"
  return 1
}

failed() {
  event bootstrap_failed "tag=$TAG" "step=$1"
  journal_step "failed_$1"
  say "the first deployment failed at: $1; stopping what it started (volumes are kept)"
  stop_and_reconcile "$1" \
    || die "what it started could not be stopped: the journal is kept, and every other deployment waits for mode recover"
  die "nothing was committed: fix the cause and run the first deployment again"
}

if journal_exists; then
  say "resuming the unresolved first deployment of $TAG (it stopped at $(journal_get step))"
else
  journal_start initial none "$TAG"
fi
say "1/6 IMDS guard"
journal_step imds_guard
guard_in_place || failed imds_guard
say "2/6 settings and secrets"
journal_step secrets
run sh "$(release_dir "$TAG")/bin/fetch-secrets.sh" || failed secrets
say "3/6 images and the backups volume"
journal_step images
run compose_for "$TAG" --profile tools pull --quiet || failed pull
run compose_for "$TAG" --profile tools run --rm prepare-backups || failed backups_volume
say "4/6 PostgreSQL and Redis"
journal_step database
run compose_for "$TAG" up -d --wait postgres redis || failed database
# The database as production's init script leaves it, asked of the final server only. On an
# empty volume the image runs the init scripts on a temporary server that answers on its socket
# alone (the marker already written, production.conf not read yet), then stops it: a health
# check on the socket passes during that. postgres/wait-final-server.sh waits (bounded) until a
# server answers over TCP, which only the final one does. By then the init scripts have ended, so
# the completion marker (their last step) is there or never will be. Then the setup itself is
# checked, not the names (postgres/check-setup.sql: the roles and their memberships, the
# owners, CONNECT, the schemas and default privileges, production.conf in effect, the final
# server). Prints what differs, or why it could not be checked; nothing when all is right.
db_psql() {  # database, psql arguments
  database="$1"
  shift
  compose_for "$TAG" exec -T postgres psql -U ada_admin -d "$database" -qtAX -v ON_ERROR_STOP=1 "$@"
}
INIT_MARKER="ada: initialised by production/01-roles-and-databases.sh"
database_problems() {
  # shellcheck disable=SC2069  # on purpose: its message (stderr) is the problem, its "up" line is dropped
  compose_for "$TAG" exec -T postgres sh /scripts/wait-final-server.sh "${ADA_DB_INIT_WAIT_SECONDS:-180}" 2>&1 > /dev/null \
    || return 0  # its message says what it saw last
  marker="$(db_psql postgres -c "SELECT coalesce(shobj_description((SELECT oid FROM pg_database WHERE datname = 'ada'), 'pg_database'), '')" 2>&1)" \
    || { echo "the completion marker could not be read: $marker"; return 0; }
  if [ "$marker" != "$INIT_MARKER" ]; then
    echo "no completion marker: the volume was initialised only in part (an interrupted first start)"
    return 0
  fi
  db_psql postgres -f /scripts/check-setup.sql 2>&1 || echo "the setup could not be checked"
}
if [ "$ADA_DRY_RUN" != 1 ]; then
  problems="$(database_problems | sed '/^$/d' | paste -sd ';' - | sed 's/;/; /g')"
  if [ -n "$problems" ]; then
    event bootstrap_failed "tag=$TAG" step=database_setup
    stop_and_reconcile database_setup || die "the database is not set up as production's (${problems}), and the stack could not be stopped: the journal is kept"
    die "the database is not set up as production's: ${problems}. Nothing was dropped: if an earlier attempt left it, remove the volume ada_postgres-data by hand (docs/runbook.md) and run the first deployment again"
  fi
fi
say "5/6 admissions, migrations, the stack, verification"
journal_step starting
start_release "$TAG" migrate || failed start
say "6/6 host units, then the state"
journal_step committing
run sh "$(release_dir "$TAG")/bin/install-host.sh" || failed host_configuration
link_current "$TAG"
release_commit "$TAG" ""
journal_clear
event bootstrap_succeeded "tag=$TAG"
say "release $TAG is running: the host is bootstrapped"
