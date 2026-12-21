#!/bin/sh
# Is a release healthy on this host? Exit 0 only if every check passes (docs/runbook.md).
#
#   verify.sh --tag sha-<40 hex> [--dry-run]
#
# Every long-running service is up and healthy; the API is ready (database and storage);
# the frontend serves the app; MLflow answers; admissions are open; the IMDS guard's rules
# are in place (ada-imds-guard check) and the metadata service answers the app network only
# (imds-probe.sh: token requests from allowed and denied containers). Changes nothing.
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
if [ "$ADA_DRY_RUN" = 1 ]; then
  say "(dry run) would check services, /ready, the frontend, MLflow, admission, the IMDS guard and probes"
  exit 0
fi

failed=0
check() {
  name="$1"
  shift
  if "$@" > /dev/null 2>&1; then
    say "ok      $name"
  else
    say "FAILED  $name"
    failed=1
  fi
}

retry() {  # up to $1 seconds
  seconds="$1"
  shift
  until "$@"; do
    seconds=$((seconds - 2))
    [ "$seconds" -gt 0 ] || return 1
    sleep 2
  done
}

services_healthy() {
  for service in postgres redis mlflow api worker frontend; do
    state="$(compose_for "$TAG" ps --format '{{.State}} {{.Health}}' "$service" 2>/dev/null)"
    [ "$state" = "running healthy" ] || return 1
  done
}

proxied() {  # through nginx to the API: an anonymous /auth/me is a 401 from the API itself
  [ "$(curl -s --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/api/v1/auth/me)" = 401 ]
}

# The containers run this release's images, by digest (release.env), not an older one's.
images_of_this_release() {
  env_file="$(release_dir "$TAG")/release.env"
  for pair in api:ADA_BACKEND_IMAGE worker:ADA_BACKEND_IMAGE frontend:ADA_FRONTEND_IMAGE mlflow:ADA_MLFLOW_IMAGE; do
    wanted="$(sed -n "s/^${pair#*:}=//p" "$env_file")"
    [ -n "$wanted" ] && [ "$(compose_for "$TAG" ps --format '{{.Image}}' "${pair%%:*}" 2>/dev/null)" = "$wanted" ] || return 1
  done
}

WAIT="${ADA_VERIFY_WAIT_SECONDS:-120}"  # how long services may take to become healthy
check "every service running and healthy" retry "$WAIT" services_healthy
check "the containers run this release's images (by digest)" images_of_this_release
check "API ready (database, storage)" retry "$((WAIT / 2))" curl -fsS --max-time 5 http://127.0.0.1:8000/ready
check "frontend serves the app" curl -fsS --max-time 5 http://127.0.0.1:8080/
check "frontend proxies the API" proxied
check "MLflow answers" compose_for "$TAG" exec -T mlflow python -c \
  "import urllib.request as u; u.urlopen('http://127.0.0.1:5000/health', timeout=5)"
admissions_open() {
  compose_for "$TAG" exec -T api python -m app.core.admission_status status | grep -q '"open": true'
}
check "admission state readable, no pause running" admissions_open
check "IMDS guard rules in place" "$ADA_IMDS_GUARD" check
check "IMDS answers the app network only (probes)" sh "$(dirname "$0")/imds-probe.sh" --tag "$TAG"

[ "$failed" = 0 ] || exit 1
say "release $TAG is healthy"
