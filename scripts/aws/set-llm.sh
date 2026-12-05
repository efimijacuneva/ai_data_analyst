#!/bin/sh
# Choose the environment's language model (docs/runbook.md, "The language model"): its settings
# and key in SSM Parameter Store, where the host's fetch-secrets.sh reads them. Run by the owner,
# with their own credentials (on Windows: .\scripts\aws\ops.ps1 llm):
#
#   sh scripts/aws/set-llm.sh --environment acceptance --region eu-north-1          # Groq (default)
#   sh scripts/aws/set-llm.sh --environment acceptance --region eu-north-1 \
#       --provider anthropic --model claude-opus-5-5 --no-base-url
#   sh scripts/aws/set-llm.sh --environment acceptance --region eu-north-1 --off    # demo model
#
# Defaults: Groq's OpenAI-compatible API with openai/gpt-oss-120b (docs/agents.md, ADR-033).
# The key is read from the terminal without echo (or from standard input when it is not a
# terminal), never from the command line; it is stored as a SecureString with the AWS-managed
# aws/ssm key through a private temporary file, and never printed. Settings and key are
# replaced if they exist. --off deletes all four parameters: the settings file's provider (the
# offline demo model) applies again.
#
# The host reads them when it fetches its secrets: at the first deployment, and at every boot
# (stop and start the instance to apply a change; compose then recreates the worker with it).
set -eu

ENVIRONMENT=""
REGION=""
PROVIDER="openai_compatible"
MODEL="openai/gpt-oss-120b"
BASE_URL="https://api.groq.com/openai/v1"
OFF=0
while [ $# -gt 0 ]; do
  case "$1" in
    --environment) ENVIRONMENT="${2:-}"; shift 2 ;;
    --region) REGION="${2:-}"; shift 2 ;;
    --provider) PROVIDER="${2:-}"; shift 2 ;;
    --model) MODEL="${2:-}"; shift 2 ;;
    --base-url) BASE_URL="${2:-}"; shift 2 ;;
    --no-base-url) BASE_URL=""; shift ;;
    --off) OFF=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
printf '%s' "$ENVIRONMENT" | grep -Eq '^[a-z][a-z0-9-]{1,30}$' || { echo "--environment <name> is required" >&2; exit 2; }
[ -n "$REGION" ] || { echo "--region is required" >&2; exit 2; }

PREFIX="/ada/$ENVIRONMENT"
NAMES="$PREFIX/config/llm_provider $PREFIX/config/llm_model $PREFIX/config/llm_base_url $PREFIX/secret/llm_api_key"

if [ "$OFF" = 1 ]; then
  # shellcheck disable=SC2086  # the names are separate arguments
  aws ssm delete-parameters --region "$REGION" --names $NAMES --query 'DeletedParameters' --output text > /dev/null
  echo "language model off: the settings file's provider applies (stop and start the instance to apply)"
  exit 0
fi

# The same rules as the host's fetch-secrets.sh, so a value the host would refuse is never stored.
case "$PROVIDER" in
  anthropic | openai_compatible) ;;
  *) echo "--provider is anthropic or openai_compatible (--off for the demo model)" >&2; exit 2 ;;
esac
printf '%s' "$MODEL" | grep -Eq '^[A-Za-z0-9._:/-]{1,200}$' || { echo "--model: letters, digits and . _ : / - only" >&2; exit 2; }
if [ "$PROVIDER" = openai_compatible ] || [ -n "$BASE_URL" ]; then
  printf '%s' "$BASE_URL" | grep -Eq '^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?$' \
    || { echo "--base-url: an https:// URL (openai_compatible needs one)" >&2; exit 2; }
fi

if [ -t 0 ]; then
  printf 'API key for %s (not shown): ' "$PROVIDER" >&2
  stty -echo
  trap 'stty echo' EXIT
  IFS= read -r key || key=""
  stty echo
  trap - EXIT
  echo >&2
else
  IFS= read -r key || true
fi
key="$(printf '%s' "$key" | tr -d '\r')"
printf '%s' "$key" | grep -Eq '^[A-Za-z0-9_-]{16,512}$' \
  || { key=""; echo "the key is 16-512 letters, digits, _ or - (nothing was stored)" >&2; exit 2; }

umask 077
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
printf '{"Name": "%s", "Type": "SecureString", "Value": "%s", "Tier": "Standard", "Overwrite": true}\n' \
  "$PREFIX/secret/llm_api_key" "$key" > "$work/input.json"
key=""
aws ssm put-parameter --region "$REGION" --cli-input-json "file://$work/input.json" > /dev/null
rm -f "$work/input.json"
echo "stored: $PREFIX/secret/llm_api_key"

put() {
  aws ssm put-parameter --region "$REGION" --name "$PREFIX/config/$1" --type String --value "$2" \
    --overwrite > /dev/null
  echo "stored: $PREFIX/config/$1 = $2"
}
put llm_model "$MODEL"
if [ -n "$BASE_URL" ]; then
  put llm_base_url "$BASE_URL"
else
  aws ssm delete-parameters --region "$REGION" --names "$PREFIX/config/llm_base_url" > /dev/null
fi
put llm_provider "$PROVIDER"  # last: the host refuses a key without a provider, never half-uses one
echo "done: the next first deployment uses it; on a running instance, stop and start it to apply"
