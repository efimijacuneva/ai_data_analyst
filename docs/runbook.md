# Runbook: the private acceptance environment

Every step here that touches AWS is the owner's, by hand, with their own MFA credentials, and
only after the gate it belongs to. Nothing in this repository runs Terraform plan or apply,
creates a resource or changes the account (D3, D4). Design: [aws.md](aws.md). Criteria:
[testing.md](testing.md#the-a0-a9-harness).

## G1: before `terraform plan`

1. **In the console** ([aws.md, section 13](aws.md#13-before-g1-and-g2-and-what-only-aws-can-show)):
   the plan (Free), the credits and their expiry, and that every service used is available on
   the plan, Object Lock and `c7i-flex.large` in eu-central-1 (and the availability zone)
   included.
2. **Identities** (D16, [aws.md, section 4](aws.md#4-iam)): which one the account has, IAM users
   with MFA or IAM Identity Center with MFA required, for the administrator that runs Terraform
   and for the restore operator; their ARNs as `aws:PrincipalArn` sees them (a user's or role's
   ARN, never an `sts:...:assumed-role/...` session); `restore_operator_identity` to match.
3. **Inputs** (`environments/acceptance/terraform.tfvars`, from `terraform.tfvars.example`; git-
   ignored, no secret): the AMI id from `/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64`,
   the Docker Compose release and the SHA-256 of its `docker-compose-linux-x86_64` from its
   release page, `expires_on` (a few days after the planned run), the administrator and restore
   ARNs. `shared`: the GitHub repository (`owner/name`), the alert email when wanted (D18).
4. **Local tools** (approval needed before installing them, D5): the AWS CLI v2 and the Session
   Manager plugin on the laptop. Terraform runs from the pinned image, with the whole
   `infrastructure` folder mounted (the user data reads `infrastructure/aws/host`):
   `docker run --rm -it -v "$PWD/infrastructure:/infra" -w /infra/terraform/<root> -e AWS_PROFILE -v ~/.aws:/root/.aws:ro <image in validate.sh> plan`.
5. `sh infrastructure/aws/validate.sh` passes.
6. Then the plans, read-only, reviewed together, **in order**, each after the one before was
   applied (G2): `bootstrap` (local state); `shared` (`terraform init -backend-config=backend.hcl`,
   the state bucket from `bootstrap`); `environments/acceptance` (it reads `shared`'s outputs
   from its state: its plan fails until `shared` exists, so at G1 its plan can only be read
   once `shared` is applied; review `shared`'s and the module's code before that).

## G2: provisioning (only after explicit approval)

1. `bootstrap`: `terraform apply` (local state; keep `terraform.tfstate` safe, it holds no secret).
2. `shared`: `terraform plan`, review, `terraform apply`. Outputs: the registry, the release and
   deploy role ARNs.
3. `environments/acceptance`: `terraform plan`, review, `terraform apply`. The instance is created
   only after its route out and its role's permissions (`depends_on`); it boots, installs the
   auto-stop first, then swap, packages, the IMDS guard, Docker, the pinned Compose plugin and
   `ada-install-bundle` (`host_ready` in `/var/log/ada/host-events.log`; `host_failed` if a step
   failed: see the console output). No release yet.
4. Secrets: `sh scripts/aws/init-secrets.sh --environment acceptance --region eu-central-1` (the
   first deployment refuses to start without them).
5. GitHub: repository variables `AWS_REGION`, `ADA_REGISTRY`, `AWS_RELEASE_ROLE_ARN`,
   `AWS_DEPLOY_ROLE_ARN` (the `shared` outputs) and `ADA_INSTANCE_ID`; two environments:
   `acceptance-release` (no reviewer; deployment branches: `main` only) and `acceptance` (the owner
   as required reviewer).
6. The first release: run **Deploy (private acceptance)** with mode `initial`, `host_dry_run` first.
   The host's dry run takes the deployment lock and reads the state, Docker's container list and
   the release's files; it pulls, starts, stops, records and commits nothing, and does not check
   health (it lists a plan, not a verdict). The release job still publishes the images. The
   release job builds, scans, pushes and smokes the images, and lists their digests and HIGH
   findings in its summary; read it, then approve the deploy job. On the host, `bootstrap.sh`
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
     run mode `recover` (with nothing committed it stops every container of the stack, clears the
     journal and starts nothing; running it again changes nothing), then mode `initial` with the
     other release.
   - **"could not be stopped: the journal is kept"**: every deployment waits. Look at
     `docker ps --filter label=com.docker.compose.project=ada` in a session, then run mode
     `recover` until it succeeds.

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
| Deploy, roll back, recover | a second release (mode `deploy`), then mode `rollback` (its run has no release job), then `deploy` again; mode `recover` on a healthy host changes nothing |
| Session Manager works with the minimal policy | a shell and a port forward (`scripts/aws/session.sh`) |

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
a reboot (`aws ec2 reboot-instances`; the stack must come back by itself), a rollback (the
workflow, mode `rollback`, then `deploy`; record after the release is back, so the record is
bound to it), and the restore from S3 above. Finally `python3.11 acceptance.py evaluate --out ...`
writes `acceptance.md` and `acceptance.json`: copy them out through a session (`cat`). Every file
carries the run's id and release; evidence of another run, another release, a log that could not
be read, or a missing value fails its criterion, and `acceptance.md` says why. Extend the
lifetime first if the run needs it (`ada-acceptance-ops` Action=extend-lifetime, Hours=...). A
failed criterion is recorded as it is; what follows is the owner's decision (D12), never a
changed threshold.

## Daily operation

- **Stop** when not in use: `aws ec2 stop-instances`. It stops by itself after 8 hours anyway,
  after two idle hours, and soon after every boot once `expires_on` has passed.
- **Start**: `aws ec2 start-instances`; the secrets come back (`ada-secrets.service`), Docker
  applies the IMDS guard and starts, then the stack (`ada-stack.service`). A new 8-hour lifetime
  begins at every boot.
- **The secrets could not be fetched at boot** (the `docker_held` alarm; Parameter Store
  unreachable, or a parameter missing): Docker and the stack stay down. `ada-secrets.service`
  retries every 30 s and starts both once it succeeds; fix the cause (`journalctl -u ada-secrets`
  in a session; `scripts/aws/init-secrets.sh` for a missing parameter).
- **Deploy**: the workflow (mode `deploy`): backup first, drained switch, automatic drained way
  back. Retrying a run for the same release rebuilds and repushes nothing.
- **Roll back**: the workflow, mode `rollback` (the previous release is still on the host; no
  build, no registry).
- **An interrupted switch** (the workflow timed out, the instance rebooted mid-switch): Action=status
  shows `INTERRUPTED SWITCH`; every other switch and the backups refuse until the workflow's mode
  `recover` (or a reboot: `ada-stack.service` recovers first) drains and starts the committed
  release.
- **Restore a database**: as the restore operator, download the backup (`restore-drill.sh`
  verifies it), copy it onto the instance through a session, and `restore.sh` it into a new
  database ([database.md](database.md)); then switch deliberately.
- **Upgrades that change admission's keys or scripts** are drained by `deploy.sh` (never two
  releases at once). A Redis that still holds the previous layout's keys: once drained,
  `docker compose ... run --rm --no-deps api python -m app.core.admission_status cleanup-legacy`.

## Teardown

1. Copy out what is to be kept (the acceptance report; a final backup if wanted, as the restore
   operator).
2. `terraform destroy` in `environments/acceptance`. The app bucket is emptied by Terraform (its
   data is disposable). The **backup bucket** is not (`force_destroy` would bypass the governance
   lock) and its destroy fails while versions remain: after the last lock expired (1 day after the
   last backup), `sh scripts/aws/empty-backup-bucket.sh --bucket ada-acceptance-backups-<account> --region eu-central-1`
   lists every version and its retention (nothing is deleted while one is locked), then
   `--delete` empties it (the backups and the backup-policy check's own objects,
   `postgres/_policy-check/...`; any other key stops it for a person to look at); run
   `terraform destroy` again.
3. `shared`: retain or destroy per the inventory below (D17). Repositories that still hold
   images need `ecr_force_delete = true` first.
4. `sh scripts/aws/leftovers.sh --region eu-central-1` must end with "nothing billable is left"
   (exit 0). INCOMPLETE (exit 2) means a check could not answer (credentials, permissions, the
   region): fix that and run it again; it is never "nothing left". The project's CloudWatch alarms
   (`ada-*`) still there are BILLABLE (exit 1) like any other leftover.
5. Compare the cost with the estimate (Billing, Cost Explorer) and note the credits left.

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
| GitHub OIDC provider, release and deploy roles | shared | nothing | nothing | owner's choice |
| Budget | shared | nothing (two budgets free; confirm) | nothing | keep while anything else exists |
| Session log group, Session Manager preferences | shared | logs per GB | nothing | with `shared` |
| State bucket | bootstrap | cents | holds every stack's state: destroy last | keep until everything else is gone |
