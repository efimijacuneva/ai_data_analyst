# infrastructure/aws

What runs on the private acceptance instance, and how it gets there. Design:
[docs/aws.md](../../docs/aws.md); operation: [docs/runbook.md](../../docs/runbook.md); the AWS
resources: [../terraform](../terraform/README.md).

**Implemented and validated locally only. Nothing here has run on AWS; no AWS resource is created
without the owner's explicit approval.**

| Path | What it is |
|---|---|
| `host/` | the host's own files, put into the user data by Terraform (never a release's): `ada-imds-guard.sh` (only the app network reaches the instance metadata service), `docker-ada.conf` (Docker's drop-in: the guard before every daemon start, then `ada-secrets-gate.sh`: on a host with a committed release, no Docker without the secrets in `/run/ada`), the guard's watch unit and timer, `ada-install-bundle.sh` (a release by its four image digests) |
| `compose.production.yml` | the production stack: four images by digest, three networks (`edge`, `app`, internal `data`; fixed bridge names), read-only roots, no capabilities, memory limits for 4 GiB, secrets from `/run/ada` (tmpfs), container logs to CloudWatch; a `tools` profile (migrate, backup, verify, prepare-backups) and a `public` profile (the TLS edge, not used in acceptance) |
| `env/acceptance.env` | the acceptance settings (not secret): the small-server candidates the A0-A9 run is to confirm; the offline demo model unless the owner sets a language model in Parameter Store (`scripts/aws/set-llm.sh`) |
| `bin/` | the host scripts: `bootstrap.sh` (the first deployment), `deploy.sh` (deploy, rollback, recover, status: locked, journalled, drained), `verify.sh` and `imds-probe.sh`, `ada-backup.sh` and `backup_to_s3.py`, `fetch-secrets.sh`, `stack.sh`, `install-host.sh`, `backup-policy-check.sh`, `host-events.sh`; `lib.sh` holds the lock, the state, the journal and the switch steps |
| `systemd/` | a release's units: secrets, the stack, the daily backup, the kernel and Docker event recorders |
| `cloudwatch-agent.json` | host memory, swap and disk metrics, and the host log files |
| `caddy/Caddyfile` | the TLS edge for a later public phase |
| `host-bundle.Dockerfile` | the host bundle image (`FROM scratch`): this directory's release files, the backup, restore and setup-check scripts (`check-setup.sql`, `wait-final-server.sh`), and the acceptance harness, built from the repository root with an allowlist (`host-bundle.Dockerfile.dockerignore`) |
| `smoke/` | the local production smoke: the exact images (by digest when given), this compose file and an S3 emulator, on the laptop |
| `tests/` | a fake host that starts empty (stateful iptables, Docker and systemctl stand-ins; failure injection), the fresh-host run of the user data and the first deployment, the backup permission checks under real Linux users, the leftovers and teardown tools against a scripted AWS CLI, and the A0-A9 evaluation against complete and corrupted evidence |
| `validate.sh` | every local check, in pinned containers (CI's Infrastructure job runs it) |
| `ops.Dockerfile` | the owner's operator container: the AWS CLI and Terraform, pinned, with the laptop's `aws login` session (`scripts/aws/ops.ps1` on Windows; ADR-037) |

Every host script refuses to run unless `/etc/ada/instance.env` exists (written by the user data),
takes `--dry-run` where it changes something, and is safe to run again. None of them touches a
development stack.

```
sh infrastructure/aws/validate.sh                                  # every local check
python infrastructure/aws/smoke/run_smoke.py --out .benchmark-out/production-smoke-<n>
```

The smoke builds the release images and starts them under the project name `ada-smoke` on ports
18000/18080, with no Docker volume (data in tmpfs and in folders under `--out`), runs the checks
and removes its containers and networks at the end (`--keep` leaves them running). It needs no
AWS account and makes no AWS call. `validate.sh`'s permission check creates two short-lived
containers and a folder in the Docker host's `/tmp`, and removes them; it creates no volume.
