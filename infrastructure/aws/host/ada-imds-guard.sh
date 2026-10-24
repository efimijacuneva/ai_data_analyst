#!/bin/sh
# ada-imds-guard: only the compose stack's app network reaches the instance metadata service
# (169.254.169.254, and with it the instance role's credentials): api, worker, mlflow and the
# backup job. The frontend, the edge proxy, PostgreSQL, Redis and any other container cannot.
#
# Host-level, not part of a release: the user data installs it before Docker is first started,
# and Docker's own unit runs it before every start of the daemon (docker.service.d/10-ada.conf),
# so no container runs, starts or restarts without it, after any boot, clean or not. A failure
# stops Docker from starting (fail closed). The rules, in the raw table's PREROUTING chain,
# which sees forwarded container traffic before routing and before Docker's own chains (Docker
# neither creates nor flushes them):
#
#   -N ADA-IMDS
#   -A ADA-IMDS -s 10.90.2.0/24 -i ada-app -j RETURN    the app bridge, from its own subnet
#   -A ADA-IMDS -j DROP                                  everything else
#   -I PREROUTING 1 -d 169.254.169.254/32 -j ADA-IMDS
#
# The host's own processes (the SSM and CloudWatch agents) send from the host and never pass
# PREROUTING. The app bridge's name is fixed in compose.production.yml.
#
#   ada-imds-guard apply   add what is missing (in order; running it again changes nothing)
#   ada-imds-guard check   exit 0 only if every rule is in place, in that order
#   ada-imds-guard watch   apply; record an ada-event when a rule had to be restored (timer)
set -eu

IPTABLES="${ADA_IPTABLES:-iptables}"
EVENTS="${ADA_LOG:-/var/log/ada}/host-events.log"
CHAIN=ADA-IMDS
IMDS=169.254.169.254/32
APP_SUBNET=10.90.2.0/24
APP_BRIDGE=ada-app

say() { printf '%s ada-imds-guard: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }

in_place() {
  "$IPTABLES" -t raw -C "$CHAIN" -s "$APP_SUBNET" -i "$APP_BRIDGE" -j RETURN 2> /dev/null \
    && "$IPTABLES" -t raw -C "$CHAIN" -j DROP 2> /dev/null \
    && "$IPTABLES" -t raw -C PREROUTING -d "$IMDS" -j "$CHAIN" 2> /dev/null \
    && [ "$("$IPTABLES" -t raw -S "$CHAIN" | sed -n 2p)" \
      = "-A $CHAIN -s $APP_SUBNET -i $APP_BRIDGE -j RETURN" ]
}

apply() {
  "$IPTABLES" -t raw -S "$CHAIN" > /dev/null 2>&1 || "$IPTABLES" -t raw -N "$CHAIN"
  # The exception first, then the drop: a chain that drops before it returns would also stop
  # the app network, never let another one through.
  "$IPTABLES" -t raw -C "$CHAIN" -s "$APP_SUBNET" -i "$APP_BRIDGE" -j RETURN 2> /dev/null \
    || "$IPTABLES" -t raw -I "$CHAIN" 1 -s "$APP_SUBNET" -i "$APP_BRIDGE" -j RETURN
  "$IPTABLES" -t raw -C "$CHAIN" -j DROP 2> /dev/null || "$IPTABLES" -t raw -A "$CHAIN" -j DROP
  "$IPTABLES" -t raw -C PREROUTING -d "$IMDS" -j "$CHAIN" 2> /dev/null \
    || "$IPTABLES" -t raw -I PREROUTING 1 -d "$IMDS" -j "$CHAIN"
  in_place || { say "the rules are not as expected after applying them"; return 1; }
}

case "${1:-}" in
  apply)
    apply
    say "in place: only $APP_BRIDGE ($APP_SUBNET) reaches $IMDS"
    ;;
  check)
    in_place || { say "MISSING: containers may reach the instance metadata service"; exit 1; }
    say "in place"
    ;;
  watch)
    in_place && exit 0
    apply
    mkdir -p "$(dirname "$EVENTS")"
    printf '%s ada-event imds_guard_restored\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$EVENTS"
    say "restored"
    ;;
  *)
    echo "usage: ada-imds-guard apply|check|watch" >&2
    exit 2
    ;;
esac
