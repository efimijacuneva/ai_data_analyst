#!/bin/sh
# Events CloudWatch alarms on, as `ada-event` lines in /var/log/ada/host-events.log (shipped by
# the CloudWatch agent; the metric filters are in Terraform):
#
#   host-events.sh kernel    kernel_oom          the kernel's out-of-memory killer acted
#   host-events.sh docker    docker_oom          a container hit its memory limit
#                            docker_die          a container exited (with its exit code)
#
# Run by ada-kernel-events.service and ada-docker-events.service; they restart it if it ends.
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"
require_host

case "${1:-}" in
  kernel)
    journalctl -k -f -n 0 -o cat \
      | grep --line-buffered -iE 'out of memory|oom-kill|oom_reaper' \
      | while IFS= read -r line; do event kernel_oom "$line"; done
    ;;
  docker)
    docker events --filter type=container --filter event=die --filter event=oom \
      --format '{{.Action}} {{.Actor.Attributes.name}} exitcode={{.Actor.Attributes.exitCode}}' \
      | while read -r action name rest; do event "docker_$action" "$name" "$rest"; done
    ;;
  *)
    die "usage: host-events.sh kernel|docker"
    ;;
esac
