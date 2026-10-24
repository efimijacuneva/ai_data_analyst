#!/bin/sh
# Create the environment's secrets in SSM Parameter Store (docs/runbook.md, G2). Run once by the
# owner, with their own MFA credentials, after Terraform has created the environment:
#
#   sh scripts/aws/init-secrets.sh --environment acceptance --region eu-central-1 [--dry-run]
#
# Each secret is random (openssl, 32 bytes as hexadecimal: no quoting needed anywhere), stored as
# a SecureString with the AWS-managed aws/ssm key, and never replaced: a parameter that exists
# already is left as it is (--no-overwrite), so running this again changes nothing. No value is
# printed, logged or passed on a command line (each goes through a private temporary file).
set -eu

ENVIRONMENT=""
REGION=""
DRY_RUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --environment) ENVIRONMENT="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
printf '%s' "$ENVIRONMENT" | grep -Eq '^[a-z][a-z0-9-]{1,20}$' || { echo "--environment is required" >&2; exit 2; }
[ -n "$REGION" ] || { echo "--region is required" >&2; exit 2; }

NAMES="postgres_password migrator_password app_password mlflow_password jwt_secret redis_password"
umask 077
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

for name in $NAMES; do
  parameter="/ada/$ENVIRONMENT/secret/$name"
  if aws ssm describe-parameters --region "$REGION" \
    --parameter-filters "Key=Name,Values=$parameter" --query 'Parameters[0].Name' --output text \
    | grep -qx "$parameter"; then
    echo "exists, kept: $parameter"
    continue
  fi
  if [ "$DRY_RUN" = 1 ]; then
    echo "(dry run) would create $parameter"
    continue
  fi
  value="$(openssl rand -hex 32)"
  printf '{"Name": "%s", "Type": "SecureString", "Value": "%s", "Tier": "Standard"}\n' \
    "$parameter" "$value" > "$work/input.json"
  value=""
  aws ssm put-parameter --region "$REGION" --no-overwrite --cli-input-json "file://$work/input.json" \
    > /dev/null
  rm -f "$work/input.json"
  echo "created: $parameter"
done
