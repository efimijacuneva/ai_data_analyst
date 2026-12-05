#!/bin/sh
# Entrypoint of the operator container (infrastructure/aws/ops.Dockerfile; on Windows,
# scripts/aws/ops.ps1 runs it). The laptop's ~/.aws is mounted at /root/.aws: the `aws login`
# session of profile $ADA_AWS_PROFILE (default ada) is the laptop's own, and when this AWS CLI
# refreshes it, the refreshed session is the laptop's too.
#
#   ada-ops check                       who the session is (aws sts get-caller-identity)
#   ada-ops login                       sign in from inside the container (aws login --remote:
#                                       open the link it prints, paste the code back), when the
#                                       laptop's session cannot be used here
#   ada-ops terraform <root> <args>     terraform -chdir=infrastructure/terraform/<root> <args>,
#                                       <root> one of bootstrap, shared, environments/acceptance
#   ada-ops <command> [<args>]          anything else, e.g. sh scripts/aws/init-secrets.sh ...
#
# Terraform's AWS provider (AWS SDK for Go v2) cannot read an `aws login` session: it gets a
# profile whose credential_process asks this AWS CLI for the session's current credentials,
# each time they run out (15 minutes), so a long apply never outlives them. The AWS CLI and
# the scripts use the session's profile directly.
set -eu
# No pager: the AWS CLI would hand its output to `less`, which waits for a key and can save its
# screen into the mounted repository (its `s` command).
export AWS_PAGER=""

profile="${ADA_AWS_PROFILE:-ada}"
printf '%s' "$profile" | grep -Eq '^[A-Za-z0-9_.-]{1,64}$' || { echo "ADA_AWS_PROFILE: a profile name" >&2; exit 2; }

if [ "${1:-}" = login ]; then
  # The real configuration file: the session it records must outlive this container.
  exec aws login --profile "$profile" --remote
fi

config="$(mktemp)"
[ ! -f /root/.aws/config ] || cat /root/.aws/config > "$config"
{
  printf '\n[profile ada-ops-terraform]\n'
  printf 'credential_process = aws configure export-credentials --profile %s --format process\n' "$profile"
  [ -z "${AWS_REGION:-}" ] || printf 'region = %s\n' "$AWS_REGION"
} >> "$config"
export AWS_CONFIG_FILE="$config"
export AWS_PROFILE="$profile"

case "${1:-}" in
  check)
    exec aws sts get-caller-identity --output table
    ;;
  terraform)
    root="${2:-}"
    case "$root" in
      bootstrap | shared | environments/acceptance) ;;
      *) echo "terraform <root> <args>: <root> is bootstrap, shared or environments/acceptance" >&2; exit 2 ;;
    esac
    shift 2
    export AWS_PROFILE=ada-ops-terraform
    # The providers and the backend settings (.terraform) in a volume of their own, when one is
    # mounted (ops.ps1): no link or executable on the laptop's file system. The state of
    # bootstrap (local), the lock files and saved plans stay in the root's folder.
    if [ -d /terraform-data ]; then
      TF_DATA_DIR="/terraform-data/$(printf '%s' "$root" | tr / -)"
      export TF_DATA_DIR
    fi
    exec terraform -chdir="infrastructure/terraform/$root" "$@"
    ;;
  "")
    sed -n '7,13p' "$0" >&2
    exit 2
    ;;
  *)
    exec "$@"
    ;;
esac
