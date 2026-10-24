#!/bin/sh
# Switch the release of this host (docs/runbook.md). Run by the ada-<environment>-deploy SSM
# document; never by hand on a laptop. The first release on a new host is bootstrap.sh's.
#
#   deploy.sh --mode deploy --tag sha-<40 hex> [--dry-run]   the next release
#   deploy.sh --mode rollback [--dry-run]                     back to the previous release
#   deploy.sh --mode recover [--dry-run]                      finish an interrupted switch
#   deploy.sh --mode status                                   what runs (changes nothing)
#
# deploy    refused unless a release is committed, its bundle is here, and a backup taken,
#           verified and uploaded right now succeeds: a failed release can always go back,
#           and a failed migration can be undone from that backup
# rollback  to the previous release, whose bundle and images are still here (no registry,
#           no GitHub): no migration runs (it runs on the schema as it is). Its backup is
#           tried; a failed one is recorded and does not stop the way back
#
# Every switch is drained: the API and the worker stop (both releases' processes, whatever
# runs), no admission lease is left, and only then does the other release start, so two
# releases never run side by side, also when a switch fails half-way and goes back. The lock
# is taken before the state is read. The switch is journalled (state/switch): an interrupted
# one (the SSM command killed, a reboot) blocks every other switch until `--mode recover`
# (stack.sh runs it at boot), which drains and starts the committed release. The state is
# committed last, after the new release passed verify.sh and its host units were installed.
# Running a release that is already running and healthy again changes nothing. With nothing
# committed, recover stops every container of the stack (an unresolved first deployment's) and
# only then clears the journal; with nothing to do, it changes nothing.
#
# --dry-run lists every step it would take. Its only effects: it takes the deployment lock
# (creating /run/lock/ada-deploy.lock, tmpfs, if missing) and reads the state, the journal,
# Docker's container list and the release's files. It pulls, backs up, stops, starts, migrates,
# journals, records and commits nothing, and runs no probe container (health is not checked:
# assumed not, so the whole plan shows). `status` is not a dry run: it runs one short-lived
# container of the release to read the admission state.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

MODE=""
TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) TAG="${2:-}"; shift 2 ;;
    --mode) MODE="${2:-}"; shift 2 ;;
    --dry-run) ADA_DRY_RUN=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done
case "$MODE" in
  deploy|rollback|recover|status) ;;
  initial) die "the first release is bootstrap.sh's (the deploy document's mode initial)" ;;
  *) die "--mode deploy|rollback|recover|status" ;;
esac
require_host

if [ "$MODE" = status ]; then
  lock_shared 30 || die "a deployment holds the lock: try again later"
else
  lock_exclusive 0 || die "another deployment is running"
fi
current="$(release_get current)"
previous="$(release_get previous)"

if [ "$MODE" = status ]; then
  printf 'environment %s\ncurrent %s\nprevious %s\nlast backup %s\n' "$ADA_ENVIRONMENT" \
    "${current:-none}" "${previous:-none}" "$(state_get last_backup_ok)"
  if journal_exists; then
    printf 'INTERRUPTED SWITCH: %s from %s to %s, at %s: run --mode recover\n' "$(journal_get mode)" \
      "$(journal_get from)" "$(journal_get to)" "$(journal_get step)"
  fi
  [ -n "$current" ] || exit 0
  compose_for "$current" ps
  compose_for "$current" run --rm --no-deps api python -m app.core.admission_status status
  exit 0
fi

# --- recover: an interrupted switch, back to what was committed -------------------------------

if [ "$MODE" = recover ]; then
  if [ -z "$current" ]; then
    # Nothing committed (an unresolved first deployment, or a host nothing was deployed to):
    # every container of the stack stops, whichever release started it (volumes are kept), and
    # only then is the journal reconciled. A stop that fails keeps it. Running this again,
    # with nothing running and no journal, changes nothing.
    if journal_exists; then
      event recover_started "to=$(journal_get to)" "step=$(journal_get step)" committed=none
      journal_step reconciling
    fi
    if ! stop_project; then
      journal_exists && journal_step reconcile_failed
      event recover_failed step=stop committed=none
      die "the containers of the stack could not be stopped: the journal is kept, and every deployment waits"
    fi
    if journal_exists; then
      journal_clear
      event recover_succeeded committed=none
    fi
    say "nothing is committed and nothing runs: the first deployment (mode initial) may run"
    exit 0
  fi
  if ! journal_exists; then
    healthy "$current" && { say "no interrupted switch; release $current is healthy"; exit 0; }
    say "no interrupted switch, but release $current is not healthy: starting it again (drained)"
  fi
  to="$(journal_get to)"
  [ -n "$to" ] && [ -f "$(release_dir "$to")/release.env" ] || to="$current"
  event recover_started "from=$(journal_get from)" "to=$to" "step=$(journal_get step)" "committed=$current"
  release_ready "$current"
  journal_exists || journal_start recover "$current" "$current"
  journal_step recovering
  drain "$to" "$current" || { journal_step recover_failed; event recover_failed step=drain; die "not drained: leases are still held"; }
  if start_release "$current" keep && run sh "$(release_dir "$current")/bin/install-host.sh"; then
    link_current "$current"
    journal_clear
    event recover_succeeded "committed=$current"
    say "release $current is running"
    exit 0
  fi
  journal_step recover_failed
  event recover_failed step=start
  die "release $current did not start: restore from the backup (docs/runbook.md)"
fi

# --- deploy and rollback ----------------------------------------------------------------------

if journal_exists; then
  die "an interrupted switch ($(journal_get mode) from $(journal_get from) to $(journal_get to), at $(journal_get step)): run --mode recover first"
fi
[ -n "$current" ] || die "no release is committed: the first one is bootstrap.sh's (mode initial)"
[ -f "$(release_dir "$current")/release.env" ] \
  || die "the running release's bundle is missing: no way back, nothing was changed"
if [ "$MODE" = rollback ]; then
  [ -n "$previous" ] || die "no previous release to roll back to"
  TAG="$previous"
fi
valid_tag "$TAG" || die "the tag must be sha-<40 hex digits>"
release_ready "$TAG"
[ -f "$ADA_RUN/config.env" ] || die "settings and secrets are not in $ADA_RUN (ada-secrets.service)"
guard_in_place || die "the IMDS guard is not in place: no container starts without it"

if [ "$MODE" = deploy ] && [ "$current" = "$TAG" ] && healthy "$TAG"; then
  say "release $TAG is already running and healthy: nothing to do"
  exit 0
fi

if [ "$MODE" = deploy ]; then
  say "pulling release $TAG (by digest)"
  run compose_for "$TAG" --profile tools pull --quiet || die "the images could not be pulled: nothing was changed"
  say "backup before the switch"
  run sh "$(release_dir "$current")/bin/ada-backup.sh" \
    || die "the backup before the switch failed: nothing was changed"
else
  # The previous release's images are still here: the registry is not needed (pulled only if
  # one went missing).
  run compose_for "$TAG" --profile tools pull --quiet --policy missing \
    || die "the previous release's images are missing and could not be pulled: nothing was changed"
  run sh "$(release_dir "$current")/bin/ada-backup.sh" \
    || event backup_failed_before_rollback "tag=$current"
fi

# Back to the release that was running, drained like any switch: whatever of the new release
# started (a partial start) stops before the old one starts again.
back() {
  event deploy_failed "tag=$TAG" "mode=$MODE" "step=$1"
  say "release $TAG failed ($1): back to $current"
  journal_step rolling_back
  if drain "$TAG" "$current" && start_release "$current" keep \
    && run sh "$(release_dir "$current")/bin/install-host.sh"; then
    journal_clear
    event rollback_succeeded "tag=$current"
    exit 1
  fi
  journal_step rollback_failed
  event rollback_failed "tag=$current"
  die "release $current did not come back: run --mode recover, or restore from the backup (docs/runbook.md)"
}

journal_start "$MODE" "$current" "$TAG"
journal_step draining
if ! drain "$current" "$TAG"; then
  say "the API and the worker did not stop, or leases are still held: starting release $current again"
  if run compose_for "$current" up -d --wait && admission_tool "$current" open --timeout 90; then
    journal_clear
    die "not drained: nothing was switched"
  fi
  journal_step restart_failed
  event deploy_failed "tag=$TAG" "mode=$MODE" step=drain
  die "not drained, and release $current did not start again: run --mode recover"
fi

journal_step starting
migrate=keep
[ "$MODE" = deploy ] && migrate=migrate
start_release "$TAG" "$migrate" || back start
journal_step committing
run sh "$(release_dir "$TAG")/bin/install-host.sh" || back host_configuration
# The release before stays the previous one when the running release was deployed again.
before="$current"
[ "$TAG" = "$current" ] && before="$previous"
release_commit "$TAG" "$before"
link_current "$TAG"
journal_clear
event deploy_succeeded "tag=$TAG" "mode=$MODE"
say "release $TAG is running"
