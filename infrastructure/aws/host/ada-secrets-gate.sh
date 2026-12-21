#!/bin/sh
# ada-secrets-gate: once a release is committed, Docker starts only with its settings and secrets
# in /run/ada. Host-level, installed by the user data; Docker's drop-in runs it before every start
# of the daemon, after the IMDS guard. Docker restarts the containers that were running when the
# host went down, as it starts: without /run/ada they would run on the environment Docker kept
# from before, and Redis without its password file. So:
#
#   no release committed   Docker starts (the first deployment fetches the secrets itself,
#                          before it starts any container: bootstrap.sh)
#   a release committed    every file fetch-secrets.sh writes must be there and not empty, or
#                          Docker does not start (exit 1, ada-event docker_held, an alarm);
#                          ada-secrets.service retries every 30 s and, once it succeeds, starts
#                          Docker and the stack itself
#
# This holds at every start of Docker: at boot, after `systemctl restart docker`, after a crash.
set -eu

STATE="${ADA_STATE:-/var/lib/ada/state}"
RUN="${ADA_RUN:-/run/ada}"
EVENTS="${ADA_LOG:-/var/log/ada}/host-events.log"

current="$(sed -n 's/^current=//p' "$STATE/release" 2> /dev/null || true)"
if [ -z "$current" ]; then
  echo "ada-secrets-gate: no release is committed: Docker may start" >&2
  exit 0
fi
missing=""
for file in config.env app.env migrate.env postgres.env mlflow.env llm.env redis.conf; do
  [ -s "$RUN/$file" ] || missing="$missing $file"
done
if [ -n "$missing" ]; then
  mkdir -p "$(dirname "$EVENTS")"
  printf '%s ada-event docker_held reason=no_secrets release=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$current" >> "$EVENTS"
  echo "ada-secrets-gate: release $current is committed, but $RUN lacks:$missing; Docker does not start until ada-secrets.service has fetched them" >&2
  exit 1
fi
echo "ada-secrets-gate: the settings and secrets of release $current are in $RUN" >&2
