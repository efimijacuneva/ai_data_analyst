#!/bin/sh
# Start or stop the committed release (ada-stack.service at boot and shutdown; the ops document's
# start-stack and stop-stack).
#
#   stack.sh up|stop [--dry-run]
#
# up    at boot, after the secrets (ada-secrets.service) and with the IMDS guard in place
#       (Docker's unit applies it before the daemon starts; checked again here). An interrupted
#       switch (state/switch) is finished first: deploy.sh --mode recover drains and starts the
#       committed release. /opt/ada/current is set to the committed release if it is not.
#       Admissions are opened before the stack is reported started (a restarted Redis pauses
#       them for one lease).
# stop  stops every container of the release (Docker then does not restart them at the next
#       boot: they were stopped, and this unit starts them, in order, after the secrets).
# Both take the deployment lock: never in the middle of a switch.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

action="${1:-}"
[ "${2:-}" = --dry-run ] && ADA_DRY_RUN=1
require_host
case "$action" in
  up)
    if journal_exists; then
      say "an interrupted switch: recovering it first"
      if [ "$ADA_DRY_RUN" = 1 ]; then
        exec sh "$(dirname "$0")/deploy.sh" --mode recover --dry-run
      fi
      exec sh "$(dirname "$0")/deploy.sh" --mode recover
    fi
    lock_exclusive 300 || die "a deployment holds the lock: not started"
    TAG="$(release_get current)"
    valid_tag "$TAG" || die "no release has been deployed on this host yet"
    release_ready "$TAG"
    guard_in_place || die "the IMDS guard is not in place: no container starts without it"
    [ "$(readlink "$ADA_ROOT/current" 2> /dev/null || true)" = "$(release_dir "$TAG")" ] || link_current "$TAG"
    run compose_for "$TAG" up -d --wait
    admission_tool "$TAG" open --timeout 90
    ;;
  stop)
    # At shutdown a switch may hold the lock: wait a minute, then stop anyway (stopping is safe).
    lock_exclusive 60 || say "a deployment holds the lock: stopping anyway"
    TAG="$(release_get current)"
    valid_tag "$TAG" || TAG="$(journal_get to)"
    valid_tag "$TAG" || die "no release on this host"
    run compose_for "$TAG" stop
    ;;
  *) die "usage: stack.sh up|stop" ;;
esac
