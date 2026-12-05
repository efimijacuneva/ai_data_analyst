# Runbook: the private acceptance environment

Every step here that touches AWS is the owner's, by hand, from the laptop, with their own
short-lived sign-in (`aws login --profile ada`: the new AWS sign-in of the account's Free plan
project, up to 12 hours), and only after the gate it belongs to. Nothing in this repository runs
Terraform plan or apply, creates a resource or changes the account (D3, D4), and no CI job holds
AWS access (ADR-037). Design: [aws.md](aws.md). Criteria:
[testing.md](testing.md#the-a0-a9-harness).

On Windows the commands are PowerShell scripts in `scripts/aws` (run from the repository root):

| Script | What it does |
|---|---|
| `ops.ps1` | Terraform and the `scripts/aws/*.sh` scripts in the operator container (`infrastructure/aws/ops.Dockerfile`: the AWS CLI and Terraform, pinned), with the laptop's `aws login` session: `check`, `init`/`plan`/`apply`/`output`/`destroy <root>`, `secrets`, `llm`, `leftovers`, `empty-backups` |
| `release.ps1` | builds, scans, pushes, then pulls back by digest, scans and smokes a release |
| `deploy.ps1` | runs `ada-acceptance-deploy` on the instance (`-Mode initial|deploy|rollback|recover|status`, `-DryRun`) and waits for it |
| `host.ps1` | `status`, `start`, `stop`, `open` (http://127.0.0.1:8080 through SSM), `shell` |

Settings: `ADA_AWS_PROFILE` (default `ada`), `ADA_REGION` (`eu-north-1`), `ADA_ENVIRONMENT`
(`acceptance`). On Linux or macOS, the same container runs with
`docker build -t ada-ops:local -f infrastructure/aws/ops.Dockerfile scripts/aws` and
`docker run --rm -it -v "$PWD:/repo" -v ~/.aws:/root/.aws -v ada-terraform-data:/terraform-data ada-ops:local <command>`.

## G1: before `terraform plan`

1. **In the console** ([aws.md, section 13](aws.md#13-before-g1-and-g2-and-what-only-aws-can-show)):
   the plan (Free), the credits and their expiry, and that every service used is available on
   the plan, Object Lock and `c7i-flex.large` in the project's region, eu-north-1, included:
   `aws ec2 describe-instance-type-offerings --region eu-north-1 --location-type availability-zone --filters Name=instance-type,Values=c7i-flex.large`
   (the zones: eu-north-1a by default) and
   `aws ec2 describe-instance-types --region eu-north-1 --instance-types c7i-flex.large --query "InstanceTypes[].FreeTierEligible"`.
   The Free plan refuses IAM OIDC providers (the AWS-managed SCP `DenyIAMRestrictedActions`),
   IAM groups, console passwords and account aliases: nothing here uses them (ADR-037).
2. **Identities** (D16, [aws.md, section 4](aws.md#4-iam)): which one the account has, for the
   administrator that runs Terraform and for the restore operator: the new AWS sign-in's project
   role (`restore_operator_identity = "sign_in_role"`), IAM Identity Center with MFA required, or
   IAM users with MFA. Their ARNs as `aws:PrincipalArn` sees them (a user's or role's ARN, its
   path included, never an `sts:...:assumed-role/...` session): with the new sign-in,
   `aws sts get-caller-identity` shows `assumed-role/AccountFullAccessRole/...`, and
   `aws iam get-role --role-name AccountFullAccessRole --query Role.Arn --output text` gives the
   ARN to use (`arn:aws:iam::<account>:role/managed/AccountFullAccessRole`). A wrong
   administrator ARN locks everyone but the root user out of the backup bucket's protection.
3. **Inputs** (`environments/acceptance/terraform.tfvars`, from `terraform.tfvars.example`; git-
   ignored, no secret): the AMI id from `/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64`,
   the Docker Compose release and the SHA-256 of its `docker-compose-linux-x86_64` from its
   release page, `expires_on` (a few days after the planned run, before the credits expire), the
   administrator and restore ARNs. `bootstrap/terraform.tfvars` and `shared/terraform.tfvars`
   from their `.example` too: the region, `state_bucket_name = "ada-terraform-state-<account>"`,
   the alert email when wanted (D18). `shared/backend.hcl` and
   `environments/acceptance/backend.hcl` from their `.example`: the state bucket and the region.
4. **Local tools** (approval needed before installing them, D5): the AWS CLI v2 (2.32.0 or later,
   for `aws login`), the Session Manager plugin and Docker Desktop on the laptop. Sign in with
   `aws login --profile ada` (choose the project on the "AWS sign-ins" page; decline the offer to
   configure AI coding agents), set the profile's region (`aws configure set region eu-north-1
   --profile ada`), and check that the operator container uses that session:
   `.\scripts\aws\ops.ps1 check`. If it cannot, `.\scripts\aws\ops.ps1 login` signs in from
   inside it. Terraform's AWS provider cannot read an `aws login` session: the container gives
   it a `credential_process` profile, which asks the AWS CLI for the session's credentials each
   time they run out (15 minutes).
5. `sh infrastructure/aws/validate.sh` passes.
6. Then the plans, read-only, reviewed together, **in order**, each after the one before was
   applied (G2): `bootstrap` (local state; `ops.ps1 init bootstrap`, `ops.ps1 plan bootstrap`);
   `shared` (`init` reads `backend.hcl`: the state bucket from `bootstrap`); `acceptance` (it
   reads `shared`'s outputs from its state: its plan fails until `shared` exists, so at G1 its
   plan can only be read once `shared` is applied; review `shared`'s and the module's code before
   that). `plan` saves `plan.tfplan` in the root's folder; `apply` applies exactly that plan.

## G2: provisioning (only after explicit approval)

1. `bootstrap`: `.\scripts\aws\ops.ps1 apply bootstrap` (local state; keep
   `infrastructure/terraform/bootstrap/terraform.tfstate` safe, it holds no secret).
2. `shared`: `ops.ps1 init shared`, `ops.ps1 plan shared`, review, `ops.ps1 apply shared`.
   Output: the registry.
3. `acceptance`: `ops.ps1 init acceptance`, `ops.ps1 plan acceptance`, review (only creations),
   `ops.ps1 apply acceptance`. The instance's hours are billed from here on; confirm the alarm
   topic's subscription email AWS sends to `alert_email`. The instance is created
   only after its route out and its role's permissions (`depends_on`); it boots, installs the
   auto-stop first, then swap, packages, the IMDS guard, Docker, the pinned Compose plugin and
   `ada-install-bundle` (`host_ready` in `/var/log/ada/host-events.log`; `host_failed` if a step
   failed: see the console output). No release yet.
4. Secrets: `.\scripts\aws\ops.ps1 secrets` (`scripts/aws/init-secrets.sh`; the first
   deployment refuses to start without them).
5. The language model (optional; without it the offline demo model answers):
   `.\scripts\aws\ops.ps1 llm` stores Groq's OpenAI-compatible endpoint, `openai/gpt-oss-120b`
   and the key, typed at a prompt that does not echo it (`scripts/aws/set-llm.sh`; other
   providers: `ops.ps1 llm --provider anthropic --model <model> --no-base-url`). Only the
   question, the schema and profile statistics leave the instance, never rows
   ([agents.md](agents.md)). `ops.ps1 llm --off` returns to the demo model. The host reads them
   when it fetches its secrets: at the first deployment and at every boot.
6. The first release, from a clean checkout of the commit to deploy (commit first: the tag is
   `sha-<commit>` and ECR tags are immutable): `.\scripts\aws\release.ps1` builds the four
   images if they are new, scans them (a fixable CRITICAL stops it), pushes them, pulls them back
   by digest, scans them again (read the HIGH findings it lists) and smokes them (the production
   stack, the API and browser smokes, backups; `-SkipSmoke` only for a release that passed it
   before). Then `.\scripts\aws\deploy.ps1 -Mode initial -DryRun`, and, once its plan reads
   right, `.\scripts\aws\deploy.ps1 -Mode initial`.
   The host's dry run takes the deployment lock and reads the state, Docker's container list and
   the release's files; it pulls, starts, stops, records and commits nothing, and does not check
   health (it lists a plan, not a verdict). On the host, `bootstrap.sh`
   establishes the secrets, the images, the database and the stack, verifies them (the IMDS
   probes included), and only then installs the host units and commits the release. If it fails,
   it stops every container of the stack and keeps the volumes; run it again (the same release)
   after fixing the cause.
   - **The database volume was initialised only in part** (no completion marker) **or is not set up
     as production's** (the message lists what differs): nothing was dropped. Remove that volume by
     hand (`docker volume rm ada_postgres-data` in a session, after reading the message) and run
     it again.
   - **"the final PostgreSQL server was not up within 180 s"** (the message says what it saw last:
     only the image's init server, a server starting or stopping, or none): nothing was checked,
     migrated or dropped. Look at the postgres container's log in a session, then run it again.
   - **Another release for the first deployment** is refused while the first one is unresolved:
     run `deploy.ps1 -Mode recover` (with nothing committed it stops every container of the
     stack, clears the journal and starts nothing; running it again changes nothing), then
     `-Mode initial` with the other release.
   - **"could not be stopped: the journal is kept"**: every deployment waits. Look at
     `docker ps --filter label=com.docker.compose.project=ada` in a session (`host.ps1 shell`),
     then run `deploy.ps1 -Mode recover` until it succeeds.
7. Open it: `.\scripts\aws\host.ps1 open` (keep the window open), then http://127.0.0.1:8080.

## Pre-flight (before A0-A9; every item must pass)

| Check | How |
|---|---|
| The stack is healthy | `ada-acceptance-ops` Action=status (no INTERRUPTED SWITCH line) |
| IMDS from the app network only | Action=imds-check: the guard's rules, then the probes: api and worker answer an IMDSv2 token request, containers on the edge network, the data network and Docker's bridge do not |
| The guard survives Docker restarting | in a session: `systemctl restart docker`, then Action=imds-check again |
| The instance role is as designed | from a shell, `aws sts get-caller-identity` works; reading another parameter path, deleting a dataset version, or reading a backup are refused |
| The backup bucket enforces its policy | Action=backup-policy-check: 7 lines, all `"ok": true` |
| A backup goes off the server | Action=backup-now, then the `backup_succeeded` metric |
| Backup files and users | in a session: `/var/lib/docker/volumes/ada_backups/_data` is `70:70 0750`, its files `0640` |
| Restore from S3 | `sh scripts/aws/restore-drill.sh ... --profile <restore role profile>` |
| Logs and alarms | log lines in `/ada/acceptance/containers` and `/host`; `aws cloudwatch set-alarm-state` on one alarm: the email arrives |
| No inbound access | the security group has no inbound rule; the instance has no key pair |
| Deploy, roll back, recover | a second release (`release.ps1`, then `deploy.ps1 -Mode deploy`), then `-Mode rollback` (no build, no registry), then `-Mode deploy` again; `-Mode recover` on a healthy host changes nothing |
| Session Manager works with the minimal policy | a shell and a port forward (`host.ps1 shell`, `host.ps1 open`; or `scripts/aws/session.sh`) |

## Acceptance run (A0-A9)

On the instance, as root (`sudo -i` in a session), with the release running:

```
cd /opt/ada/current/acceptance/scripts
python3.11 acceptance.py run --release /opt/ada/current --out /var/lib/ada/acceptance/a1
python3.11 acceptance.py browser --release /opt/ada/current --out /var/lib/ada/acceptance/a1
python3.11 acceptance.py drills --release /opt/ada/current --out /var/lib/ada/acceptance/a1
```

`run` and `drills` first read the capacity settings as the release's settings file sets them
and as the running api and worker run them (their own effective settings, and their image by
digest); they refuse to start ("refused before anything ran") when one is missing, outside the
application's bounds, or not the same everywhere. That is a deployment to fix (redeploy the
release), never a setting to change for the run.

Then the operator's drills, each recorded with
`python3.11 acceptance.py record --release /opt/ada/current --out ... --item reboot|rollback|s3_restore --passed yes|no --detail ...`:
a reboot (`aws ec2 reboot-instances`; the stack must come back by itself), a rollback
(`deploy.ps1 -Mode rollback`, then `-Mode deploy`; record after the release is back, so the
record is bound to it), and the restore from S3 above. Finally `python3.11 acceptance.py evaluate --out ...`
writes `acceptance.md` and `acceptance.json`: copy them out through a session (`cat`). Every file
carries the run's id and release; evidence of another run, another release, a log that could not
be read, or a missing value fails its criterion, and `acceptance.md` says why. Extend the
lifetime first if the run needs it (`ada-acceptance-ops` Action=extend-lifetime, Hours=...). A
failed criterion is recorded as it is; what follows is the owner's decision (D12), never a
changed threshold.

## Daily operation

- **Sign in** (each day; a session lasts up to 12 hours): `aws login --profile ada`, then
  `$env:AWS_PROFILE = "ada"` in each new PowerShell window for plain `aws` commands.
- **Stop** when not in use: `.\scripts\aws\host.ps1 stop`. It stops by itself after 8 hours
  anyway, after two idle hours, and soon after every boot once `expires_on` has passed. Stopped,
  only its disk, the images and the logs are billed.
- **Start**: `.\scripts\aws\host.ps1 start` (it waits until SSM reaches the instance); the
  secrets come back (`ada-secrets.service`), Docker applies the IMDS guard and starts, then the
  stack (`ada-stack.service`). A new 8-hour lifetime begins at every boot.
- **Open**: `.\scripts\aws\host.ps1 open`, then http://127.0.0.1:8080 while the window stays
  open.
- **The language model**: `ops.ps1 llm` (a new key or model) or `ops.ps1 llm --off`, then stop and
  start the instance: the host fetches the settings at boot, and compose recreates the worker
  with them.
- **The secrets could not be fetched at boot** (the `docker_held` alarm; Parameter Store
  unreachable, or a parameter missing): Docker and the stack stay down. `ada-secrets.service`
  retries every 30 s and starts both once it succeeds; fix the cause (`journalctl -u ada-secrets`
  in a session; `scripts/aws/init-secrets.sh` for a missing parameter).
- **Deploy**: commit, `release.ps1`, then `deploy.ps1 -Mode deploy`: backup first, drained
  switch, automatic drained way back. Running `release.ps1` again for the same release rebuilds
  and repushes nothing.
- **Roll back**: `deploy.ps1 -Mode rollback` (the previous release is still on the host; no
  build, no registry).
- **An interrupted switch** (`deploy.ps1` timed out, the instance rebooted mid-switch):
  Action=status shows `INTERRUPTED SWITCH`; every other switch and the backups refuse until
  `deploy.ps1 -Mode recover` (or a reboot: `ada-stack.service` recovers first) drains and starts
  the committed release.
- **Restore a database**: as the restore operator, download the backup (`restore-drill.sh`
  verifies it), copy it onto the instance through a session, and `restore.sh` it into a new
  database ([database.md](database.md)); then switch deliberately.
- **Upgrades that change admission's keys or scripts** are drained by `deploy.sh` (never two
  releases at once). A Redis that still holds the previous layout's keys: once drained,
  `docker compose ... run --rm --no-deps api python -m app.core.admission_status cleanup-legacy`.

## Teardown

1. Copy out what is to be kept (the acceptance report; a final backup if wanted, as the restore
   operator).
2. `.\scripts\aws\ops.ps1 destroy acceptance`. The app bucket is emptied by Terraform (its
   data is disposable). The **backup bucket** is not (`force_destroy` would bypass the governance
   lock) and its destroy fails while versions remain: after the last lock expired (1 day after the
   last backup), `.\scripts\aws\ops.ps1 empty-backups` (`scripts/aws/empty-backup-bucket.sh`)
   lists every version and its retention (nothing is deleted while one is locked), then
   `ops.ps1 empty-backups --delete` empties it (the backups and the backup-policy check's own
   objects, `postgres/_policy-check/...`; any other key stops it for a person to look at); run
   `ops.ps1 destroy acceptance` again.
3. `shared`: retain or destroy per the inventory below (D17; `ops.ps1 destroy shared`).
   Repositories that still hold images need `ecr_force_delete = true` first.
4. `.\scripts\aws\ops.ps1 leftovers` (`scripts/aws/leftovers.sh`) must end with "nothing billable is left"
   (exit 0). INCOMPLETE (exit 2) means a check could not answer (credentials, permissions, the
   region): fix that and run it again; it is never "nothing left". The project's CloudWatch alarms
   (`ada-*`) still there are BILLABLE (exit 1) like any other leftover.
5. Compare the cost with the estimate (Billing, Cost Explorer) and note the credits left. On the
   Free plan, finish before the credits expire or run out: the plan ends then, and what still
   runs depends on upgrading the account (the console's plan page says what happens).

**Inventory: what each stack leaves, what it costs, what blocks its removal**

| Resource | Stack | Costs while it exists | Depends on / blocked by | Default after acceptance |
|---|---|---|---|---|
| EC2 instance, its gp3 disk, its public IPv4 | acceptance | per hour (stopped: the disk only) | nothing | destroy |
| App bucket (datasets, MLflow artifacts) | acceptance | per GB-month | emptied by Terraform | destroy |
| Backup bucket | acceptance | per GB-month (MB here) | Object Lock: versions locked 1 day; emptied by `empty-backup-bucket.sh` after that | destroy the day after |
| VPC, subnet, IGW, S3 gateway endpoint, security group | acceptance | nothing | the instance | destroy |
| Log groups (containers, host), alarms, metric filters, SNS topic | acceptance | logs per GB; alarms beyond the free ones | nothing | destroy |
| IAM instance and restore roles, SSM documents and parameters | acceptance | nothing | nothing | destroy |
| ECR repositories (4) and their images | shared | per GB-month of images | images: `ecr_force_delete` | owner's choice (D17); destroy unless the next run is near |
| Budget | shared | nothing (two budgets free; confirm) | nothing | keep while anything else exists |
| Session log group, Session Manager preferences | shared | logs per GB | nothing | with `shared` |
| State bucket | bootstrap | cents | holds every stack's state: destroy last | keep until everything else is gone |
