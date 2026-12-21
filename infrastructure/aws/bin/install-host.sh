#!/bin/sh
# Install this release's host configuration: systemd units (secrets and stack at boot, the
# event recorders, the daily backup) and the CloudWatch agent's configuration (docs/aws.md).
# Run by bootstrap.sh and deploy.sh once a release passed verify.sh, before its state is
# committed; running it again changes nothing that is already in place. The IMDS guard is not
# a release's: the user data installs it, before Docker ever starts.
#
#   install-host.sh [--dry-run]
set -eu
# shellcheck source=lib.sh
. "$(dirname "$0")/lib.sh"

[ "${1:-}" = --dry-run ] && ADA_DRY_RUN=1
require_host
BUNDLE="$(cd "$(dirname "$0")/.." && pwd)"
SYSTEMD_DIR="${ADA_SYSTEMD_DIR:-/etc/systemd/system}"
AGENT_CONFIG="${ADA_AGENT_CONFIG:-/opt/aws/amazon-cloudwatch-agent/etc/ada.json}"
AGENT_CTL="${ADA_AGENT_CTL:-/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl}"
UNITS="ada-secrets.service ada-stack.service ada-kernel-events.service ada-docker-events.service
ada-backup.service ada-backup.timer"

changed=0
for unit in $UNITS; do
  if ! cmp -s "$BUNDLE/systemd/$unit" "$SYSTEMD_DIR/$unit"; then
    run install -m 0644 "$BUNDLE/systemd/$unit" "$SYSTEMD_DIR/$unit"
    changed=1
  fi
done
[ "$changed" = 0 ] || run systemctl daemon-reload
# Enabled for the next boot; the stack runs already (started by the deployment itself).
run systemctl enable ada-secrets.service ada-stack.service ada-kernel-events.service \
  ada-docker-events.service ada-backup.timer
run systemctl restart ada-kernel-events.service ada-docker-events.service
run systemctl start ada-backup.timer

# The CloudWatch agent: host metrics (memory, swap, disk) and the host's event log.
rendered="$(sed -e "s|@NAMESPACE@|ADA/$ADA_ENVIRONMENT|g" \
  -e "s|@LOG_GROUP_HOST@|/ada/$ADA_ENVIRONMENT/host|g" "$BUNDLE/cloudwatch-agent.json")"
if [ "$(cat "$AGENT_CONFIG" 2> /dev/null || true)" != "$rendered" ]; then
  if [ "$ADA_DRY_RUN" = 1 ]; then
    say "(dry run) would write $AGENT_CONFIG and reload the CloudWatch agent"
  else
    printf '%s\n' "$rendered" > "$AGENT_CONFIG"
    "$AGENT_CTL" -a fetch-config -m ec2 -s -c "file:$AGENT_CONFIG"
  fi
fi
say "host configuration of $(basename "$BUNDLE") in place"
