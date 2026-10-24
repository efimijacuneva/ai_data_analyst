#!/bin/sh
# The private acceptance environment's only way in (docs/runbook.md): SSM Session Manager.
# Needs the AWS CLI and the Session Manager plugin on the laptop (G2 prerequisite).
#
#   sh scripts/aws/session.sh shell   --instance i-... --region eu-central-1
#   sh scripts/aws/session.sh forward --instance i-... --region eu-central-1   # localhost:8080
#
# Shell sessions are logged to CloudWatch (/ada/ssm-sessions); port forwarding is not: only its
# start and end appear in CloudTrail, never the traffic.
set -eu

mode="${1:-}"
shift || true
INSTANCE=""
REGION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --instance) INSTANCE="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
printf '%s' "$INSTANCE" | grep -Eq '^i-[0-9a-f]{8,17}$' || { echo "--instance i-... is required" >&2; exit 2; }
[ -n "$REGION" ] || { echo "--region is required" >&2; exit 2; }

case "$mode" in
  shell) exec aws ssm start-session --region "$REGION" --target "$INSTANCE" ;;
  forward)
    exec aws ssm start-session --region "$REGION" --target "$INSTANCE" \
      --document-name AWS-StartPortForwardingSession \
      --parameters '{"portNumber":["8080"],"localPortNumber":["8080"]}' ;;
  *) echo "usage: session.sh shell|forward --instance i-... --region <region>" >&2; exit 2 ;;
esac
