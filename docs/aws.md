# AWS Deployment

> **Status:** implemented and validated **locally only**: Terraform, the production compose
> stack, the host's scripts and units, CI/CD and the acceptance harness exist and pass their
> checks without AWS ([IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md)). **Nothing exists in
> AWS.** Provisioning waits for G1 (the owner reviews `terraform plan`) and G2 (the owner
> approves creating resources); a public endpoint needs its own later approval. Operations:
> [runbook.md](runbook.md). What only a real instance can show is listed in section 13.

## 1. What runs where

```mermaid
flowchart TB
    op([Operator laptop<br/>the owner's aws login session]) -->|SSM Session Manager: shell, or port forward to 127.0.0.1:8080| ssm
    op -->|release.ps1: build, scan, push; read the digests| ecr
    op -->|deploy.ps1: ssm:SendCommand ada-acceptance-deploy| ssm

    subgraph aws["AWS eu-north-1 (configurable), one AZ"]
        subgraph vpc["VPC 10.42.0.0/24: one public subnet, no NAT"]
            subgraph ec2["EC2 c7i-flex.large, AL2023 x86_64, gp3 30 GiB encrypted<br/>security group: no inbound; outbound 443 only; IMDSv2"]
                fe[frontend nginx<br/>127.0.0.1:8080]
                api[api]
                wk[worker]
                mlf[mlflow]
                pg[(postgres)]
                rd[(redis)]
            end
        end
        vpce[S3 gateway endpoint]
        app[("S3 app bucket<br/>datasets/, mlflow/")]
        bk[("S3 backup bucket<br/>versioned, Object Lock,<br/>conditional writes only")]
        ecr[(ECR: backend, frontend,<br/>mlflow, host bundle<br/>immutable tags)]
        cw[CloudWatch Logs, metrics,<br/>alarms -> SNS email]
        ssm[SSM: Session Manager, Run Command,<br/>Parameter Store]
    end
    fe --> api
    api & wk & mlf --> vpce --> app
    ec2 -->|PutObject with If-None-Match only| vpce --> bk
    ec2 -->|pull by digest| ecr
    ec2 -->|logs, metrics| cw
    ec2 -->|settings and secrets| ssm
```

| Component | Where | What it does |
|---|---|---|
| frontend (nginx) | the instance, edge network | the UI and the same-origin `/api` proxy; listens on 127.0.0.1 only |
| api, worker | the instance, app and data networks | the application, unchanged; heavy steps in killable children; admission in Redis |
| mlflow | the instance, app and data networks | tracking; artifacts in `s3://<app bucket>/mlflow/` |
| postgres, redis | the instance, internal data network | the production roles and `production.conf`; Redis with AOF, `noeviction` and a password |
| backup job | the instance, systemd timer (daily 03:00 UTC) and before every deploy | dump, restore drill, conditional upload (section 10) |
| IMDS guard | the host, before Docker | only the app network reaches the instance metadata service (section 3) |
| edge (Caddy) | compose profile `public` | TLS for a later public phase; **never started** in acceptance |
| S3, ECR, IAM/STS, SSM, CloudWatch, SNS, Budgets | AWS managed | storage, images, identity, administration and secrets, monitoring, alerts, cost alerts |

Not used, on purpose: RDS, ElastiCache, ALB, NAT gateway, interface endpoints, Secrets Manager,
customer-managed KMS keys, Route 53, GuardDuty, Inspector, Security Hub, Config (cost, or
trials that start billing). Trivy's findings about them are accepted one by one in
`infrastructure/terraform/.trivyignore.yaml` (section 13).

## 2. Files

```
infrastructure/terraform/
  bootstrap/                the state bucket (local state, once)
  shared/                   ECR, the budget, session logging (no CI identity: ADR-037)
  modules/private_bucket/   private, versioned, TLS-only bucket (+ optional Object Lock)
  modules/environment/      network, security group, IAM, instance + user data, buckets and
                            their policies, SSM documents and parameters, logs, alarms, SNS
  environments/acceptance/  the private acceptance environment (thin root)
  .trivyignore.yaml         accepted misconfiguration findings, each with its reason
infrastructure/aws/
  host/                     the host's own files, put into the user data by Terraform: the IMDS
                            guard, Docker's drop-in, the guard's timer, ada-install-bundle
  compose.production.yml    the production stack; env/acceptance.env its settings
  bin/                      bootstrap, deploy, verify, IMDS probes, backup, secrets, events,
                            stack (POSIX sh; lib.sh holds the lock, the state and the journal)
  systemd/                  a release's units; cloudwatch-agent.json; caddy/Caddyfile (public)
  host-bundle.Dockerfile    the host bundle image (an immutable, scanned release artifact)
  ops.Dockerfile            the owner's operator container: the AWS CLI and Terraform, pinned
  smoke/                    the local smoke of the production stack (run_smoke.py)
  tests/                    the fake-host tests, the fresh-host run, the permission checks;
                            validate.sh runs every check
scripts/acceptance.py       the A0-A9 harness (docs/testing.md)
scripts/aws/                the owner's tools: ops.ps1 (Terraform and the *.sh scripts in the
                            operator container), release.ps1, deploy.ps1, host.ps1; init-secrets,
                            set-llm, leftovers, empty-backup-bucket, restore-drill, session
.github/workflows/          ci.yml (+ infrastructure, image scans); no deployment workflow
```

## 3. Network and access

- **No inbound rule at all** in the acceptance environment, no public application endpoint, no
  SSH, no key pair. The instance has a public IPv4 address only for its own outbound HTTPS
  (SSM, ECR, CloudWatch, STS, packages), since a NAT gateway or interface endpoints are billed
  by the hour; S3 goes through the free gateway endpoint.
- **Access** is SSM Session Manager only (`scripts/aws/session.sh`): a shell, or port forwarding
  of 127.0.0.1:8080 to the laptop for the browser. Shell sessions are logged to
  `/ada/ssm-sessions`; **port-forwarding traffic is not logged**, only the session's start and end
  appear in CloudTrail.
- **Run Command** only through two documents: `ada-acceptance-deploy` (a mode from a list; a tag
  of 40 hex digits and four image digests for `initial` and `deploy` only) and
  `ada-acceptance-ops` (status, backup now, extend lifetime, stop or start the stack, IMDS check,
  backup-policy check).
- **IMDSv2 only**, hop limit 2 so containers can reach it, and **the IMDS guard**
  (`infrastructure/aws/host/ada-imds-guard.sh`) lets only the app network do so. It is the host's,
  not a release's: the user data installs it before Docker first starts, and Docker's own unit
  runs it before every start of the daemon (`ExecStartPre`; a guard that cannot be applied keeps
  Docker from starting). Docker restarts containers while it starts, so a guard that ran after it
  would leave them a window, at every boot, clean or not. Its rules are in the iptables `raw`
  table's `PREROUTING` chain, which Docker neither creates nor flushes: traffic to
  169.254.169.254 passes only from the `ada-app` bridge (a fixed name in the compose file) and its
  subnet; everything else is dropped. The host's own agents send from the host and never pass
  there. A timer checks the rules every minute and restores a missing one
  (`ada-event imds_guard_restored`, an alarm). The multi-homed api routes through the app
  network because compose's network names sort that way (`ada_app` first).
- **IMDS probes** (`bin/imds-probe.sh`, part of `verify.sh`): an IMDSv2 token request and an
  `iam/info` read from api and worker must answer; the same request from one-off containers on
  the edge network, the data network and Docker's default bridge must not. Asking both in one run
  tells a working guard from a missing metadata service or a wrong hop limit. Each probe reports
  what happened (`ran`, `reached`, `answered`): an allowed one needs its answer, a denied one must
  not reach the service at all (an HTTP error is a reach), and a probe that did not run (no image,
  no such network, the program failing, no report) is BROKEN, never read as denied. No credential
  is ever requested.
- **Networks** (compose): `edge` (frontend, api), `app` (api, worker, mlflow, backup: egress
  and IMDS), `data` (postgres, redis: `internal`, no route out).

## 4. IAM

| Principal | May | Never |
|---|---|---|
| Instance role (shared by the containers on the app network) | S3 Get/Put/Delete on `app/datasets/*`; Get/Put on `app/mlflow/*`; ListBucket on the app bucket (HeadBucket for `/ready`); **PutObject only** on `backups/postgres/*`; ECR pull of the four repositories; its own log groups; PutMetricData in `ADA/acceptance`; its own parameters `/ada/acceptance/*`; a minimal SSM-agent set (Session Manager, Run Command) | anything else on the backup bucket (explicit `NotAction` deny); `s3:DeleteObjectVersion`, versioning or lifecycle changes anywhere; other parameters (the managed `AmazonSSMManagedInstanceCore` is not used because it reads every parameter) |
| The owner (their own `aws login` session, short-lived; the project's role) | Terraform, pushing a release's images, running the deploy and ops documents, starting and stopping the instance, sessions | being held by anything but the owner's laptop: no CI identity, no stored key (ADR-037; the Free plan refuses IAM OIDC providers) |
| `ada-acceptance-backup-restore` (a person, one hour) | list and read backups | delete, change retention |
| Administrators (`admin_principal_arns`, D16) | the only ones that may delete backups, bypass the governance lock or change the backup bucket's protection | |

**Identities (D16), as the account actually has them.** The bucket policy and the restore role
match `aws:PrincipalArn`, which is an IAM user's ARN, a role's ARN, or the account root, never an
`sts:...:assumed-role/...` session ARN (Terraform refuses those). With IAM users, the
administrator and the restore operator sign in with MFA, and the restore role requires
`aws:MultiFactorAuthPresent`. With IAM Identity Center, MFA is enforced at its own sign-in and
its role sessions never carry that key: `restore_operator_identity = "identity_center"` then
trusts the permission set's role (`arn:aws:iam::<account>:role/aws-reserved/sso.amazonaws.com/<region>/AWSReservedSSO_<set>_*`,
matched with `ArnLike`) instead; the administrators are listed the same way. The new AWS sign-in
(`aws login`, a Free plan project) works like Identity Center: its sessions are of the project's
role, `arn:aws:iam::<account>:role/managed/AccountFullAccessRole` (the path is part of
`aws:PrincipalArn`), which `restore_operator_identity = "sign_in_role"` trusts and
`admin_principal_arns` lists; MFA is the sign-in's. Which one the account uses, and that its
sign-in requires MFA, are G1 checks.

Both buckets refuse the instance role unless the request comes through the VPC endpoint
(`aws:SourceVpce`): stolen instance credentials are useless elsewhere. None of these policies
has been evaluated by AWS yet: the pre-flight (runbook) exercises each one before A0-A9.

## 5. Secrets

The six secrets (PostgreSQL superuser and three roles, the JWT secret, the Redis password) are
created once by the owner with `scripts/aws/init-secrets.sh` as SecureString parameters
(`/ada/acceptance/secret/*`, the AWS-managed `aws/ssm` key, never overwritten, no value printed
or put on a command line). Terraform never holds a secret value; it writes only non-secret
settings (`/ada/acceptance/config/*`: bucket names, log group, registry). `bin/fetch-secrets.sh`
writes them into tmpfs (`/run/ada`, root-only files; `redis.conf` readable by the redis
container): run by `bootstrap.sh` on the first deployment, and by `ada-secrets.service` at every
boot, before Docker.

**The language model** is optional and stored the same way, by the owner with
`scripts/aws/set-llm.sh` (`ops.ps1 llm`): `config/llm_provider`, `config/llm_model`,
`config/llm_base_url` (String) and `secret/llm_api_key` (SecureString, read at a prompt that does
not echo it, never on a command line). All of them or none: without them the settings file's
offline demo model answers; a partial or malformed set stops `fetch-secrets.sh`, as a missing
secret does. The settings go into `config.env` (the API needs the provider for the per-user daily
limit), the key into `llm.env`, which only the worker reads: it is the one process that calls the
model, over the instance's outbound HTTPS (Groq by default, `openai/gpt-oss-120b`).

They do **not** stay off the disk altogether. Docker copies each container's environment, the
`env_file` values included, into its configuration under `/var/lib/docker/containers/<id>/`
(root only, on the encrypted root volume), where it stays while the container exists; and
PostgreSQL keeps the roles' password hashes in its data volume. They never reach an image, the
user data, Terraform state, a log or the repository. Root on the host, and anyone allowed to use
Docker (`docker inspect`), can read them: on this host that is root and the SSM sessions.

## 6. The production stack

`infrastructure/aws/compose.production.yml`, settings in `env/acceptance.env` (APP_ENV=production,
the fake LLM, the small-server settings, the candidate child limits). The images are named by
digest: `release.env` (written by `ada-install-bundle`) holds `ADA_BACKEND_IMAGE` and the others as
`<repository>:<tag>@sha256:<digest>`, and `bootstrap.sh`, `deploy.sh` and `stack.sh` refuse a
release whose images are not pinned that way.

| Service | Memory (swap on top) | CPUs | PIDs | Root | Other |
|---|---|---|---|---|---|
| postgres | 640 MiB (none) | 1.5 | 200 | writable | `oom_score_adj -500`; data checksums; production roles |
| redis | 96 MiB (none) | 0.5 | 64 | writable | `maxmemory 64mb noeviction`, AOF, password, `oom_score_adj -500` |
| mlflow | 448 MiB (+128) | 1.0 | 128 | writable | |
| api | 1408 MiB (+384) | 2.0 | 256 | read-only, `/tmp` on disk | `oom_score_adj 200`; 127.0.0.1:8000 for the harness's probe |
| worker | 1408 MiB (+256) | 2.0 | 256 | read-only, `/tmp` on disk | `oom_score_adj 200` |
| frontend | 32 MiB (none) | 0.5 | 64 | read-only, tmpfs for nginx | 127.0.0.1:8080 |

Every service: `restart: unless-stopped`, `no-new-privileges`, all capabilities dropped (the
PostgreSQL image gets back only what its entrypoint needs; Redis runs as the image's redis user,
999:1000, from the start and needs none), a health check, CloudWatch
logging in non-blocking mode (a logging outage never stalls a container). Redis's password file
is mounted with `create_host_path: false`: missing, Docker refuses to start Redis instead of
creating a directory in its place. One-off tools (`migrate`, `backup`, `verify`,
`prepare-backups`) are in the `tools` profile. The local smoke checks all of this on the
release's own images.

## 7. Memory budget

The 4 GiB size is **unverified**: only the acceptance run (A0-A9) on the instance decides, and
its thresholds are fixed ([testing.md](testing.md)). What is known:

| | Measured (Run H, Docker Desktop) | Ceiling here |
|---|---|---|
| OS, Docker, agents | not measured (the A0 idle phase measures it; 500-600 MiB assumed) | none |
| postgres | 45 MiB with 32 MB shared buffers; `production.conf` has 256 MB (estimate about 0.6 GB busy, [database.md](database.md)) | 640 MiB |
| api (incl. its children) | 1,215 MiB at the heaviest (the mixed spreadsheet's upload child 766 MiB) | 1,408 MiB |
| worker (incl. the training child) | 585 MiB (the training measured ran in the API) | 1,408 MiB |
| mlflow, redis, frontend | 329, 10, 3 MiB | 448, 96, 32 MiB |

- **The ceilings add up to more than the host**: they are per container, sized to each one's
  own peak; admission bounds how many heavy steps run at once, not their memory. If every limit
  were hit at once the stack would need about 4.2 GiB. The acceptance run's **combined maximum**
  holds every slot at once and proves it: the largest upload is admitted first, then the
  50,000 x 50 training, an ML job, two loops of the largest query and a burst of cold model
  loads start; the API's and worker's logs give each step's slot interval and each load's. It
  counts only if every slot (upload 1, query 2, training 1: the capacity the release runs with,
  read from the running api and worker and bound to its settings file) was held at the same
  time for at least 5 s with as many model loads overlapping in that window as the release
  allows (`ML_MAX_MODEL_LOADS`, 2; never fewer); otherwise it fails as an incomplete capacity
  test. If A3 or A4 fail, the response is the owner's (D12: one query slot, tighter
  child limits, or a larger instance with approval). No threshold moves.
- **Child limits** (D11), calibrated locally on the production images (`run_smoke.py`): the
  mixed-type spreadsheet at the upload limit passed at `UPLOAD_MAX_MEMORY_MB=768` and failed at
  640; the largest benchmark query passed at `QUERY_MAX_MEMORY_MB=384` in the stack (an isolated
  probe failed at 384) and failed at 256. Acceptance starts with **1024 and 512** and measures
  again. A limit counts committed memory (`RLIMIT_DATA`), so the backend image has pyarrow's
  allocator (mimalloc) commit memory on use (`MIMALLOC_ARENA_EAGER_COMMIT=0`): by default it
  commits each 1 GiB reservation at once, which on the host took all of the 1024 MiB upload
  limit, and every upload failed as "over the limit", a 15-row file included. Committed on
  use, a step counts no more than in the calibration above. Over a limit a step answers 422, also when native code aborts the child instead of
  raising (`StepDiedError` under a limit is reported as the limit): with the fixes, every
  calibration step over its limit answered 422 (`DATASET_LIMIT_EXCEEDED` at 640 and 512,
  `QUERY_RESOURCE_LIMIT` at 256 and 192), where before one was reported as a malformed file and
  one answered 500.
- **Answers**: the parent receives a child's answer into one buffer of its size and unpickles
  from it (peak: the answer plus the objects it becomes). Measured on the production images
  (smoke, per request): the uploads 2.7-14 KB, the largest query about 5 KB, the 50,000 x 50
  training about 23 KB; the large data stays in storage, not in answers (security.md, section 8).

## 8. A new host, and every boot

**First boot** (the user data, once per instance, in this order): the auto-stop and the expiry
date (whatever fails after, the instance does not run on); swap; packages (three tries); the IMDS
guard and Docker's drop-in; Docker (whose first start applies the guard; checked right after);
the pinned Compose plugin (checksum); `ada-install-bundle`; `host_ready`. No release, setting or
secret yet. A failed first boot records `host_failed`.

**The first deployment** (`bin/bootstrap.sh`, the deploy document's mode `initial`) needs
nothing a release would install: it establishes, in order, under the deployment lock and a
journal, (1) that the IMDS guard is in place, (2) the settings and secrets
(`fetch-secrets.sh`, refusing missing parameters), (3) the images by digest and the backups
volume (`prepare-backups`), (4) PostgreSQL and Redis, then the database as production's init
script leaves it, asked of the final server only. On an empty volume the image runs the init
scripts on a temporary server that answers on its socket alone (the marker already written,
production.conf not read yet), then stops it and starts the final server on TCP:
`postgres/wait-final-server.sh` waits for an answer over TCP and a session showing
`listen_addresses` set (bounded, 180 s; on a timeout it says what it saw last), and the
production health check asks over TCP too, so nothing that depends on PostgreSQL starts on the
init server. Then the completion marker (the init scripts' last step: there, or never), then
`postgres/check-setup.sql` (the final server, the roles' attributes and memberships, the owners,
CONNECT, the schemas' CREATE, the application's default privileges, production.conf's settings
in effect). A volume an earlier attempt left half-initialised, or set up otherwise, is refused,
never dropped.
Then (5) admissions, migrations, the stack and `verify.sh` with the IMDS probes, and only then
(6) the release's host units (`install-host.sh`: secrets and stack at boot, the backup timer),
`/opt/ada/current` and the committed state. A failure stops every container of the stack (the
volumes are kept) and commits nothing.

The journal of a first deployment is never overwritten. Unresolved (interrupted, or its stop
failed), it can be resumed by the same release only; any other first deployment is refused until
`deploy.sh --mode recover` has stopped every container the unresolved one left and cleared the
journal (with nothing committed, recover starts nothing; run again, it changes nothing). A stop
that fails keeps the journal (`cleanup_failed_<step>`, `reconcile_failed`) and blocks every
deployment.

**Every later boot**: `ada-secrets.service` fills `/run/ada`; Docker starts after it (its drop-in)
and applies the guard first, then restarts the containers that were running when the host went
down (after a clean shutdown they were stopped by `ada-stack.service`, so none); then
`ada-stack.service` (guard checked) starts the committed release in order and opens admissions.
An interrupted switch is finished first (section 9).

**Secrets that cannot be fetched** (Parameter Store unreachable, a parameter missing): on a host
with a committed release, Docker's drop-in runs `ada-secrets-gate` before the daemon, and Docker
does not start without every settings and secrets file in `/run/ada` (`ada-event docker_held`,
an alarm); `ada-stack.service` requires both, so nothing of the stack runs either.
`ada-secrets.service` retries every 30 s and, once it succeeded, starts Docker and the stack. A
Docker restart with `/run/ada` filled passes the gate; a host with nothing committed starts
Docker without secrets (the first deployment fetches them itself).

## 9. Deployments

A release is its four images' **digests** (backend, frontend, MLflow and the **host bundle**:
compose file, settings, scripts, units, agent configuration, the PostgreSQL scripts and the
acceptance harness), under the immutable tag `sha-<commit>`. The owner runs both steps by hand
from the laptop, with their own `aws login` session (D15, ADR-037):

1. **`scripts/aws/release.ps1`**, from a clean checkout of the commit: if the release's tags are
   not all in ECR, it builds the images, stops on a fixable CRITICAL vulnerability (D9) and
   pushes the missing tags only (an existing tag is never pushed again). Then, always, it reads
   the four digests from ECR, pulls exactly those images by digest, scans them again (the
   CRITICAL gate, and the HIGH findings listed for the owner to read) and **smokes them**
   (`run_smoke.py --digests`: the production compose stack, an S3 emulator, the API smokes, the
   browser smoke, backups and a restore). Running it again for a published release builds and
   pushes nothing;
2. **`scripts/aws/deploy.ps1`** (the owner, after reading the scan): runs
   `ada-acceptance-deploy` with the tag and the digests read from ECR, and waits for its outcome.
   `ada-install-bundle` pulls the bundle by digest into `/opt/ada/releases/<tag>` and records the
   four digests in its `release.env` (a tag installed with other digests is refused); `initial`
   runs its `bootstrap.sh`, `deploy` its `deploy.sh`. **`rollback`, `recover` and `status` need no
   release**: they run the committed release's `deploy.sh` on the host alone, from its recorded
   digests and local images (pulled only if one went missing), whatever is checked out on the
   laptop.

`deploy.sh` (POSIX sh, refuses to run anywhere without `/etc/ada/instance.env`, `--dry-run`):

- **the lock first**, then the state: one switch at a time; status takes it shared;
- `deploy` only with a committed release whose bundle is here, and only after a backup taken,
  verified and uploaded **right then** succeeds; `rollback` to the previous release (no
  migration: it runs on the schema as it is; its backup is tried, and a failed one is recorded);
- **drained**: the API and worker stop (both releases' containers, whatever runs), `admission_status
  wait-drained` sees no lease left (the tools of both releases are tried), and only then does the
  other release start: Redis and PostgreSQL, `admission_status open`, migrations (`deploy` only),
  the stack, `verify.sh` (the images by digest, health, the IMDS probes). Not drained, or the
  stop failed: the running release starts again and nothing switches;
- **a failure after the switch began goes back drained** too (whatever of the new release started
  stops before the old one starts again), and a failure of the old one to come back leaves the
  switch journalled;
- **journalled** (`state/switch`): an interrupted switch (the SSM command killed, a reboot) blocks
  every other switch, and every backup, until `--mode recover`, which `stack.sh` also runs at
  boot: it drains and starts the committed release;
- **the state is committed last**: after `verify.sh` passed and the release's host units were
  installed, in one rename (current and previous together); `/opt/ada/current` follows, also by
  rename;
- migrations must keep the previous release working on the new schema (expand, then contract);
  deploying the running, healthy release again changes nothing.

**A dry run** (`--dry-run`; `deploy.ps1 -DryRun`) lists what would happen. It takes the
deployment lock (`/run/lock/ada-deploy.lock`) and reads the state, Docker's container list and the
release's files; it pulls, starts, stops, records and commits nothing, and runs no probe
container (`ada-install-bundle --dry-run` logs in to nothing and writes nothing; a release not yet
installed ends the dry run there). Health is not checked, so a dry run does not say a switch
would succeed. `status` is not a dry run: it reads only.

## 10. Backups and restores

- **Daily and before every deploy** (`bin/ada-backup.sh`, under the deployment lock when the
  timer runs it): `prepare-backups` (the volume as below; changes nothing when it is so),
  `backup.sh` as postgres (dump, row-count manifest, checksums; unique names), `verify-backup.sh`
  in a throwaway server for each, then `bin/backup_to_s3.py` uploads the dump, the manifest, the
  checksums and the marker to `s3://<backup bucket>/postgres/<db>/`, each with
  **`If-None-Match: *`** and its SHA-256, which S3 checks. A backup counts only when all steps
  succeed (`ada-event backup_succeeded`; an alarm fires when none arrived for a day).
- **Files and users** (tested under real Linux users, modes and capabilities:
  `tests/permissions_check.py`): the backups volume belongs to postgres (uid/gid 70), 0750, its
  files 0640. `prepare-backups` (root with CHOWN, FOWNER and DAC_READ_SEARCH only) sets that up on
  a new volume (root's, 0755); `backup.sh`, the drill and `restore.sh` run as postgres; the
  uploader (uid 10001) reads through group 70 (`group_add`) and cannot write; nobody else can
  read. No folder is ever world-writable.
- **The bucket** is separate from the application's, versioned, with **Object Lock in
  GOVERNANCE mode, 1 day** in acceptance (D6; 14 days is the production plan), expiry after 35
  days (a lifecycle rule cannot remove a version that is still locked).
- **Its policy enforces** (`modules/environment/storage.tf`):
  - a `PutObject` or `CompleteMultipartUpload` without `If-None-Match` is denied to everyone
    (`Null s3:if-none-match = true` with `s3:ObjectCreationOperation = true`, AWS's documented
    pattern), so no object can be replaced, whatever a client does;
  - deleting, bypassing the lock, changing retention, versioning, lifecycle or the policy:
    denied to everyone but the administrators;
  - reading or listing: denied to everyone but the restore operator and the administrators;
  - the instance role only through the VPC endpoint; TLS only.
  Copying objects into the bucket is impossible with this policy (backups never copy).
- **Tested locally**: the upload's order, conditions and refusals (stubbed S3), and against the
  S3 emulator in the smoke (a second upload of the same backup replaces nothing: 412).
  **Enforcement by AWS itself is only checked at the pre-flight**: `ada-acceptance-ops
  backup-policy-check` writes, rewrites, deletes, reads, lists and shortens retention as the
  instance role and must get exactly 403, accepted, 412, 403, 403, 403, 403
  (`bin/backup_policy_check.py`).
- **Restore**: the owner assumes the restore role and runs `scripts/aws/restore-drill.sh`: the
  newest complete backup is downloaded into a folder of the owner's alone (0700, files 0600),
  mounted read-only, copied by root into the container (DAC_OVERRIDE, CHOWN, SETUID, SETGID
  only) and drilled there as postgres (`verify-copy.sh`); the server's own marker is not trusted.
  A real restore then uses `restore.sh` into a new database ([database.md](database.md),
  [runbook.md](runbook.md)).

## 11. Monitoring

- **Logs**: `/ada/acceptance/containers` (every container, one stream each), `/ada/acceptance/host`
  (`ada-event` lines: kernel and Docker out-of-memory events, container exits, backups,
  deploys, bootstraps, recoveries, IMDS-guard restorations, auto-stops) and `/ada/ssm-sessions`;
  7 days (D7).
- **Host metrics** (CloudWatch agent, `ADA/acceptance`): available memory, swap in use, root
  disk use. **Metrics from logs** publish only when an event happens (quiet metrics cost
  nothing).
- **Alarms** (SNS email, D18): available memory under 400 MiB for 5 min (A3's threshold), swap
  over 512 MiB for 10 min (A4's), disk over 80 %, a failed status check, any out-of-memory kill,
  any container exit with a non-zero code, a failed backup, no backup for a day, a failed
  deploy, bootstrap, rollback or recovery, a restored IMDS rule, a failed first boot or Docker
  held back for missing secrets, an overdue
  stop or an unkillable step, Redis unreachable for admission (5 in 5 min) or for rate limits,
  ten 5xx in 5 min; and an alarm that **stops the instance** after two idle hours. The agent is
  configured by the first deployment: events from before it (a failed first boot) are in
  `/var/log/ada/host-events.log` and the console output.

## 12. Cost controls and teardown

- **AWS Budgets alerts are not a spending cap**: $10 a month, alerts at $2, $5 and $8 actual and
  at the forecast (D13). Nothing stops spending at a threshold. The budget counts usage before
  credits (`include_credit = false`): with the default, credits that pay the bill would keep it
  at $0, and it would never alert while they run down. On the Free plan AWS itself also emails
  when 50, 25 and 10 % of the credits remain, and 15, 7 and 2 days before the plan ends; when
  either runs out, the account closes (90 days to upgrade before its resources are deleted).
- **The instance stops itself** 8 hours after every boot unless extended (`ada-extend`, at most 24
  h), and soon after boot once `expires_on` has passed; `terraform plan` warns after that date.
  The idle alarm stops it after two idle hours. These are installed by the user data, before
  any release, so they hold even if nothing else works.
- **A stopped instance still costs**: its disk, any snapshot, the buckets' objects, the ECR
  images, the log groups and the alarms. Only `terraform destroy` and the leftovers check end
  that (runbook, "Teardown"). `scripts/aws/leftovers.sh` (read-only) answers only when every
  check answered: an AWS error, expired credentials, AccessDenied, a region that is not enabled
  or a listing cut off makes the result INCOMPLETE (exit 2), never "nothing left"; the project's
  CloudWatch alarms (`ada-*`) still there count as billable (exit 1).
- **The backup bucket after its lock**: `terraform destroy` cannot remove a bucket with versions,
  and `force_destroy` would bypass the governance lock, so it stays off. Once the last lock has
  expired, `scripts/aws/empty-backup-bucket.sh` (the owner, as an administrator) lists every
  version and its retention, deletes nothing while one is still locked, never uses the governance
  bypass, deletes each version by its id with `--delete`, and lists the bucket again: empty, then
  `terraform destroy` removes it. The backup-policy check's own objects
  (`postgres/_policy-check/<UTC stamp>-<8 hex>`, locked like a backup) go with the backups once
  their lock expired; any other key stops it (exit 2) for a person to look at. ECR repositories with images need `ecr_force_delete=true` in
  `shared` (D17: decided at teardown, from the inventory in the runbook).

| Item (estimates to confirm with the AWS pricing pages) | Hourly | 24x7 a month |
|---|---|---|
| c7i-flex.large | about $0.097 (measured for eu-central-1; eu-north-1 is in the same range, confirm) | about $71 |
| public IPv4 | $0.005 | $3.65 |
| gp3 30 GiB | | about $2.90 |
| S3, ECR, CloudWatch, SNS, SSM | | cents to a few dollars |

One 8-hour acceptance day is about $1 to $1.50; a forgotten instance about $75 a month. Which
of these the Free plan's credits cover must be confirmed in the console (section 13).

## 13. Before G1 and G2, and what only AWS can show

Checked in the AWS console by the owner, not assumed:

- the account plan (Free), its credits, their expiry and what they cover; the plan's 6-month end;
- that the Free plan allows every service used here: EC2 with `c7i-flex.large` in eu-north-1
  (`aws ec2 describe-instance-types --region eu-north-1 --instance-types c7i-flex.large --query "InstanceTypes[].FreeTierEligible"`,
  and its availability zone), S3 with **Object Lock**, ECR, CloudWatch (agent metrics, alarms,
  logs), SNS email, SSM (Session Manager, Run Command, Parameter Store), Budgets, IAM roles. The
  Free plan's AWS-managed SCP refuses IAM OIDC providers (`iam:*Provider*`), IAM groups, console
  passwords and account aliases: nothing here needs them (ADR-037);
- the AMI id, the Docker Compose release and its checksum (Terraform variables);
- the identities (D16): the new AWS sign-in's project role, IAM Identity Center with MFA
  required, or IAM users with MFA; their ARNs as `aws:PrincipalArn` sees them, paths included
  (section 4);
- the accepted Trivy findings (`.trivyignore.yaml`): no customer-managed keys, no VPC flow logs,
  no S3 access logging, egress to any address on 443, an unencrypted alert topic.

**Shown locally, by stand-ins** (tests and `validate.sh`; docs/testing.md): the scripts' order,
refusals, locking, journal and recovery on a host that starts empty, under failure injection;
the user data and the first deployment on a fresh container's real paths; the start order the
units declare; backup and restore permissions under real Linux users and capabilities; the
leftovers and teardown tools' handling of AWS errors; the A0-A9 evaluation's refusal of
incomplete evidence, and the collector's own output passing into it (a stand-in stack); the
first deployment waiting out the PostgreSQL image's init server (on the real image).

**Not verified until G2** (only AWS can show it): IAM evaluation of every policy above, the
restore role with the account's real identity type, S3's enforcement of conditional writes and
Object Lock, the minimal SSM-agent permissions, the Session Manager preferences document, the
IMDS guard on AL2023's kernel and Docker (that Docker leaves the raw table's rules alone, that
the api's default route is the app network, the probes' answers), the unit order as systemd
applies it at a real boot, the CloudWatch agent's metric names and dimensions, the alarms'
evaluation (the one-day backup alarm in particular), the Compose plugin on AL2023, the operator
container with a real `aws login` session (Terraform through `credential_process`), and the
4 GiB size.
