#!/bin/sh
# Probe the instance metadata service the way a container would, from where it must answer and
# from where it must not (on the instance only: verify.sh, the ops document's imds-check, the
# pre-flight). IMDSv2: a PUT for a session token, then a GET of iam/info with it (the instance
# profile's name: no credential is ever requested or printed).
#
#   imds-probe.sh --tag sha-<40 hex>    exit 0 only if every probe ran and is as expected
#
#   allowed  api and worker (the app network; api is on edge too, and must route through app)
#   denied   one-off containers of the backend image on the edge network alone, on the data
#            network alone, and on Docker's default bridge
#
# Every probe reports what happened: it ran; it reached the metadata service (any HTTP answer,
# an error status included, means it is reachable); it got its token and iam/info. Allowed
# needs the answer; denied needs a probe that ran and reached nothing. A probe that did not run
# at all (its container, image or network missing, the program broken) is neither: it fails
# the check as BROKEN, never counts as denied. With the allowed ones answering in the same run,
# a denied one shows the guard stopped it, not a missing metadata service or the hop limit.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tag) TAG="${2:-}"; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done
require_host
valid_tag "$TAG" || die "the tag must be sha-<40 hex digits>"
release_ready "$TAG"
backend="$(sed -n 's/^ADA_BACKEND_IMAGE=//p' "$(release_dir "$TAG")/release.env")"

PROBE='
import json, urllib.error, urllib.request as u
def call(method, path, headers):
    request = u.Request("http://169.254.169.254" + path, method=method, headers=headers)
    with u.urlopen(request, timeout=3) as answer:
        return answer.status, answer.read().decode()
result = {"ran": True, "reached": False, "answered": False}
try:
    status, token = call("PUT", "/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    result["reached"] = True
    status_info, info = call("GET", "/latest/meta-data/iam/info", {"X-aws-ec2-metadata-token": token})
    result["answered"] = status == 200 and bool(token) and status_info == 200 and "InstanceProfileArn" in info
except urllib.error.HTTPError as exc:
    result["reached"], result["error"] = True, f"HTTP {exc.code}"
except (urllib.error.URLError, OSError) as exc:
    result["error"] = type(getattr(exc, "reason", exc)).__name__
print(json.dumps(result))
'

failed=0
probe() {  # name, allowed|denied, command...
  name="$1" wanted="$2"
  shift 2
  if ! out="$("$@" 2> /dev/null)"; then
    say "BROKEN  $name: the probe did not run (its container, image or network)"
    failed=1
    return 0
  fi
  result="$(printf '%s\n' "$out" | grep '^{"ran": true' | tail -n 1)"
  if [ -z "$result" ]; then
    say "BROKEN  $name: the probe gave no result"
    failed=1
  elif [ "$wanted" = allowed ] && ! printf '%s' "$result" | grep -q '"answered": true'; then
    say "FAILED  $name: not answered, expected allowed ($result)"
    failed=1
  elif [ "$wanted" = denied ] && ! printf '%s' "$result" | grep -q '"reached": false'; then
    say "FAILED  $name: reached the metadata service, expected denied ($result)"
    failed=1
  else
    say "ok      $name: $wanted"
  fi
}

probe "api (app network)" allowed compose_for "$TAG" exec -T api python -c "$PROBE"
probe "worker (app network)" allowed compose_for "$TAG" exec -T worker python -c "$PROBE"
for network in "${ADA_PROJECT}_edge" "${ADA_PROJECT}_data" bridge; do
  if ! docker network inspect "$network" > /dev/null 2>&1; then
    say "BROKEN  a container on $network only: no such network"
    failed=1
    continue
  fi
  probe "a container on $network only" denied \
    docker run --rm --network "$network" --entrypoint python "$backend" -c "$PROBE"
done
[ "$failed" = 0 ] || die "the instance metadata service is reachable where it must not be, not where it must, or a probe did not run"
say "IMDS: reachable from the app network only"
