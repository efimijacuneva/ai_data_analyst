#!/bin/sh
# shellcheck disable=SC2016  # the backticks are JMESPath literals for --query, not shell
# What is left in the account that costs or blocks a teardown (docs/runbook.md, "Teardown").
# Read-only: describe, list and get calls only. Run by the owner, with their credentials, after
# `terraform destroy`, and whenever in doubt:
#
#   sh scripts/aws/leftovers.sh --region eu-central-1
#
# Every check must answer. A call that fails (expired or missing credentials, AccessDenied, a
# region that is not enabled, throttling, a listing cut off part-way: the AWS CLI v2 reads
# every page and fails if one fails) leaves that check UNKNOWN, and the result is never
# "nothing left" then.
#
# Exit 0  every check answered and nothing billed by the hour or by the GB remains
#      1  billable resources remain (an instance in any state but terminated, a volume, a
#         snapshot, an Elastic IP, a NAT gateway, an interface endpoint, a bucket, a repository
#         with images, a log group, the project's CloudWatch alarms); the rest is listed for
#         the inventory
#      2  the answer is incomplete: the UNKNOWN checks are named, with the error's first line
set -eu

REGION=""
while [ $# -gt 0 ]; do
  case "$1" in
    --region) REGION="${2:-}"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
[ -n "$REGION" ] || { echo "--region is required" >&2; exit 2; }
export AWS_PAGER=""  # never an interactive pager; every page is read
err="$(mktemp)"
trap 'rm -f "$err"' EXIT

incomplete() {
  echo "INCOMPLETE: $*: nothing can be said about what is left" >&2
  exit 2
}

version="$(aws --version 2>&1 || true)"
case "$version" in aws-cli/2.*) ;; *) incomplete "the AWS CLI v2 is needed (found: ${version:-none})" ;; esac
account="$(aws sts get-caller-identity --query Account --output text 2> "$err")" \
  || incomplete "the credentials do not work ($(head -n 1 "$err"))"
opt_in="$(aws ec2 describe-regions --region "$REGION" --region-names "$REGION" --all-regions \
  --query 'Regions[0].OptInStatus' --output text 2> "$err")" \
  || incomplete "region $REGION cannot be described ($(head -n 1 "$err"))"
case "$opt_in" in
  opt-in-not-required|opted-in) ;;
  *) incomplete "region $REGION is not enabled for this account ($opt_in)" ;;
esac
echo "account $account, region $REGION"

found=0
unknown=0
check() {  # billable|listed, label, command...
  kind="$1" label="$2"
  shift 2
  if out="$("$@" 2> "$err")"; then
    lines="$(printf '%s\n' "$out" | sed '/^None$/d;/^$/d')"
    if [ -z "$lines" ]; then
      printf 'clear     %s\n' "$label"
    elif [ "$kind" = billable ]; then
      printf 'BILLABLE  %s\n%s\n\n' "$label" "$lines"
      found=1
    else
      printf 'listed    %s\n%s\n\n' "$label" "$lines"
    fi
  else
    printf 'UNKNOWN   %s: %s\n' "$label" "$(head -n 1 "$err")"
    unknown=1
  fi
}
a() { aws --region "$REGION" --output text "$@"; }
images_in() {  # nothing when the repository is empty; a failed call fails the check
  count="$(a ecr list-images --repository-name "$1" --query 'length(imageIds)')" || return 1
  [ "$count" = 0 ] || printf '%s images\n' "$count"
}

check billable "EC2 instances (not terminated)" a ec2 describe-instances \
  --filters Name=tag:Project,Values=ada Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down \
  --query 'Reservations[].Instances[].[InstanceId,InstanceType,State.Name]'
check billable "EBS volumes" a ec2 describe-volumes --filters Name=tag:Project,Values=ada \
  --query 'Volumes[].[VolumeId,Size,State]'
check billable "EBS snapshots (own)" a ec2 describe-snapshots --owner-ids self \
  --query 'Snapshots[].[SnapshotId,VolumeSize,StartTime]'
check billable "Elastic IPs" a ec2 describe-addresses --query 'Addresses[].[PublicIp,AllocationId]'
check billable "NAT gateways" a ec2 describe-nat-gateways --filter Name=state,Values=pending,available \
  --query 'NatGateways[].[NatGatewayId,State]'
check billable "Interface VPC endpoints" a ec2 describe-vpc-endpoints \
  --filters Name=vpc-endpoint-type,Values=Interface --query 'VpcEndpoints[].[VpcEndpointId,ServiceName]'
check billable "S3 buckets named ada-*" a s3api list-buckets --query 'Buckets[?starts_with(Name, `ada-`)].Name'
check billable "CloudWatch log groups /ada/" a logs describe-log-groups --log-group-name-prefix /ada/ \
  --query 'logGroups[].[logGroupName,storedBytes]'

# ECR: every repository of this project, then each one's images (a failure in any is UNKNOWN).
if repos="$(a ecr describe-repositories \
  --query 'repositories[?starts_with(repositoryName, `ai-data-analyst-`)].repositoryName' 2> "$err")"; then
  repos="$(printf '%s\n' "$repos" | tr '\t' '\n' | sed '/^None$/d;/^$/d')"
  [ -n "$repos" ] || printf 'clear     %s\n' "ECR repositories ai-data-analyst-*"
  for repo in $repos; do
    check billable "ECR images in $repo" images_in "$repo"
  done
else
  printf 'UNKNOWN   %s: %s\n' "ECR repositories" "$(head -n 1 "$err")"
  unknown=1
fi

# Alarms cost beyond the free ones, and the project's must be gone before anything is "clear".
check billable "CloudWatch alarms ada-*" a cloudwatch describe-alarms --alarm-name-prefix ada- \
  --query 'MetricAlarms[].AlarmName'
check listed "SNS topics" a sns list-topics --query 'Topics[?contains(TopicArn, `:ada-`)].TopicArn'
check listed "SSM parameters /ada/" a ssm get-parameters-by-path --path /ada/ --recursive \
  --query 'Parameters[].Name'
check listed "IAM roles ada-*" a iam list-roles --query 'Roles[?starts_with(RoleName, `ada-`)].RoleName'
check listed "Budgets" a budgets describe-budgets --account-id "$account" --query 'Budgets[].BudgetName'

if [ "$unknown" = 1 ]; then
  echo "INCOMPLETE: some checks did not answer (UNKNOWN above): nothing can be said about what is left"
  exit 2
fi
if [ "$found" = 1 ]; then
  echo "billable resources remain (above)"
  exit 1
fi
echo "nothing billable is left"
