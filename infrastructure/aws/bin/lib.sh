#!/bin/sh
# Shared by the host scripts (sourced, never run). POSIX sh.
#
# Safety: every script refuses to run unless /etc/ada/instance.env exists, which only the
# instance's user data writes, so nothing here can act on a laptop or the development stack.
# Every action that changes something goes through `run`, which only prints it under
# --dry-run (ADA_DRY_RUN=1).
#
# State (ADA_STATE): `release` holds the committed release and the one before it, written in
# one atomic rename; `switch` is the journal of a switch in progress (bootstrap.sh, deploy.sh):
# while it exists, nothing but `deploy.sh --mode recover` (also run at boot by stack.sh) acts.
# Releases are switched under one lock, taken before the state is read.

ADA_ROOT="${ADA_ROOT:-/opt/ada}"
ADA_STATE="${ADA_STATE:-/var/lib/ada/state}"
ADA_RUN="${ADA_RUN:-/run/ada}"
ADA_INSTANCE_ENV="${ADA_INSTANCE_ENV:-/etc/ada/instance.env}"
ADA_LOG="${ADA_LOG:-/var/log/ada}"
ADA_LOCK_DIR="${ADA_LOCK_DIR:-/run/lock}"
ADA_IMDS_GUARD="${ADA_IMDS_GUARD:-/usr/local/sbin/ada-imds-guard}"
ADA_PROJECT=ada
ADA_DRY_RUN="${ADA_DRY_RUN:-0}"
TAG_PATTERN='^sha-[0-9a-f]\{40\}$'

say() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
}

die() {
  say "error: $*"
  exit 1
}

# Event lines for CloudWatch (metric filters match "ada-event <name>").
event() {
  if [ "$ADA_DRY_RUN" = 1 ]; then
    say "(dry run) event $*"
    return 0
  fi
  mkdir -p "$ADA_LOG"
  printf '%s ada-event %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$ADA_LOG/host-events.log"
}

run() {
  if [ "$ADA_DRY_RUN" = 1 ]; then
    say "(dry run) $*"
    return 0
  fi
  "$@"
}

require_host() {
  [ -f "$ADA_INSTANCE_ENV" ] \
    || die "$ADA_INSTANCE_ENV is missing: not an ADA host, nothing was done"
  # shellcheck disable=SC1090
  . "$ADA_INSTANCE_ENV"
  : "${ADA_ENVIRONMENT:?ADA_ENVIRONMENT missing in $ADA_INSTANCE_ENV}"
  : "${AWS_REGION:?AWS_REGION missing in $ADA_INSTANCE_ENV}"
}

valid_tag() {
  printf '%s\n' "$1" | grep -q "$TAG_PATTERN"
}

release_dir() {
  printf '%s/releases/%s' "$ADA_ROOT" "$1"
}

# A release can run only as ada-install-bundle left it: its four images pinned by digest.
release_ready() {
  env_file="$(release_dir "$1")/release.env"
  [ -f "$env_file" ] || die "release $1 is not installed on this host (ada-install-bundle)"
  for name in ADA_BACKEND_IMAGE ADA_FRONTEND_IMAGE ADA_MLFLOW_IMAGE; do
    grep -Eq "^$name=[^ ]+:$1@sha256:[0-9a-f]{64}\$" "$env_file" \
      || die "release $1: $name is not pinned to a digest in release.env"
  done
}

# --- the lock ---------------------------------------------------------------------------------

# Exclusive: one switch at a time, waiting up to $1 seconds (0: fails at once when a deployment
# holds it). Taken before the state is read or changed; held until exit.
lock_exclusive() {
  [ "${ADA_LOCK_HELD:-0}" = 1 ] && return 0  # a child of the script that holds it
  mkdir -p "$ADA_LOCK_DIR"
  exec 9> "$ADA_LOCK_DIR/ada-deploy.lock"
  if [ "$1" -gt 0 ]; then
    flock -w "$1" 9 || return 1
  else
    flock -n 9 || return 1
  fi
  ADA_LOCK_HELD=1
  export ADA_LOCK_HELD
}

lock_shared() {
  [ "${ADA_LOCK_HELD:-0}" = 1 ] && return 0
  mkdir -p "$ADA_LOCK_DIR"
  exec 9> "$ADA_LOCK_DIR/ada-deploy.lock"
  flock -s -w "${1:-30}" 9
}

# --- state -------------------------------------------------------------------------------------

state_get() {
  [ -f "$ADA_STATE/$1" ] && cat "$ADA_STATE/$1" || true
}

state_set() {
  if [ "$ADA_DRY_RUN" = 1 ]; then
    say "(dry run) state $1 = $2"
    return 0
  fi
  mkdir -p "$ADA_STATE"
  printf '%s\n' "$2" > "$ADA_STATE/$1.tmp" && mv "$ADA_STATE/$1.tmp" "$ADA_STATE/$1"
}

release_get() {  # current | previous
  [ -f "$ADA_STATE/release" ] || return 0
  sed -n "s/^$1=//p" "$ADA_STATE/release"
}

# The committed release and the one before it, in one rename: never half of a switch.
release_commit() {  # current previous
  state_set release "current=$1
previous=$2"
}

journal_exists() {
  [ -f "$ADA_STATE/switch" ]
}

journal_get() {
  [ -f "$ADA_STATE/switch" ] || return 0
  sed -n "s/^$1=//p" "$ADA_STATE/switch"
}

journal_start() {  # mode from to
  state_set switch "mode=$1
from=$2
to=$3
step=started"
}

journal_step() {
  state_set switch "mode=$(journal_get mode)
from=$(journal_get from)
to=$(journal_get to)
step=$1"
}

journal_clear() {
  run rm -f "$ADA_STATE/switch"
}

# /opt/ada/current, which the systemd units run from, switched by one rename.
link_current() {
  run ln -sfn "$(release_dir "$1")" "$ADA_ROOT/current.new"
  run mv -T "$ADA_ROOT/current.new" "$ADA_ROOT/current"
}

# --- compose -----------------------------------------------------------------------------------

# docker compose for the release with tag $1 (its own bundle, compose file and settings).
compose_for() {
  tag="$1"
  shift
  dir="$(release_dir "$tag")"
  docker compose -p "$ADA_PROJECT" -f "$dir/compose.production.yml" \
    --env-file "$ADA_RUN/config.env" --env-file "$dir/release.env" "$@"
}

# Every running container of the stack, whichever release started it (compose's project label):
# what an interrupted first deployment may have left. Stopped, then checked: nothing may be
# left running. Under --dry-run only the listing happens.
project_containers() {
  docker ps -q --filter "label=com.docker.compose.project=$ADA_PROJECT"
}

stop_project() {
  ids="$(project_containers)" || return 1
  if [ -n "$ids" ]; then
    # shellcheck disable=SC2086  # one argument per container id
    run docker stop $ids > /dev/null || return 1
  fi
  [ "$ADA_DRY_RUN" = 1 ] && return 0
  left="$(project_containers)" || return 1
  [ -z "$left" ]
}

admission_tool() {  # release, admission_status arguments
  release="$1"
  shift
  run compose_for "$release" run --rm --no-deps api python -m app.core.admission_status "$@"
}

guard_in_place() {
  run "$ADA_IMDS_GUARD" check
}

# Stop every API and worker process of whichever release runs (compose stops containers by
# service, whatever their image), then wait until no admission lease is left. The tools of
# both releases are tried: either one's processes may have held the leases.
drain() {  # release that may have run, release whose tools to try next
  say "stopping the API and the worker (drained switch)"
  run compose_for "$1" stop api worker || return 1
  admission_tool "$1" wait-drained --timeout 45 && return 0
  [ "$2" = "$1" ] && return 1
  admission_tool "$2" wait-drained --timeout 45
}

# Start release $1 and verify it. Migrations only when $2 is "migrate": a rollback or a
# recovery runs an earlier release on the schema as it is (migrations expand, then contract).
start_release() {  # release, migrate|keep
  run compose_for "$1" up -d --wait postgres redis || return 1
  # A new or restarted Redis pauses admissions for one lease: wait it out before anyone asks.
  admission_tool "$1" open --timeout 90 || return 1
  if [ "$2" = migrate ]; then
    run compose_for "$1" --profile tools run --rm migrate || return 1
  fi
  run compose_for "$1" up -d --wait --remove-orphans || return 1
  admission_tool "$1" open --timeout 90 || return 1
  run sh "$(release_dir "$1")/bin/verify.sh" --tag "$1"
}

# verify.sh is read-only but starts probe containers: a dry run does not run it, and goes on as if
# the release were not healthy (it then shows the whole plan).
healthy() {
  if [ "$ADA_DRY_RUN" = 1 ]; then
    say "(dry run) would check whether release $1 is healthy (verify.sh): not checked, assumed not"
    return 1
  fi
  sh "$(release_dir "$1")/bin/verify.sh" --tag "$1" > /dev/null 2>&1
}
