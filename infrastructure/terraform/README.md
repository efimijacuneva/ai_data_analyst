# infrastructure/terraform

The AWS resources of the private acceptance environment (ADR-017, ADR-034, ADR-035). Design:
[docs/aws.md](../../docs/aws.md); procedure and gates: [docs/runbook.md](../../docs/runbook.md).

**Implemented and validated locally only (`fmt`, `init -backend=false`, `validate`, Trivy). No
plan or apply has been run against an AWS account. Plans and applies are the owner's, by hand,
with MFA credentials, after the G1 and G2 gates; CI never runs Terraform.**

| Root | State | What it creates |
|---|---|---|
| `bootstrap/` | local | the state bucket (versioned, encrypted, TLS only, no public access) |
| `shared/` | S3 | the ECR repositories (immutable tags, scan on push), the GitHub OIDC provider, the release role (the `acceptance-release` environment: ECR push and read only) and the deploy role (the `acceptance` environment, the owner as reviewer: one SSM document), the budget and its alerts, Session Manager's preferences and log group |
| `environments/acceptance/` | S3 | the environment module, with acceptance's values |
| `modules/environment/` | | VPC, one public subnet, the S3 gateway endpoint, a security group with no inbound rule, the instance (IMDSv2, encrypted gp3, no key pair; created after its route out and its role's permissions) and its user data (with `infrastructure/aws/host`'s files), the instance and restore roles, the app and backup buckets, SSM documents and parameter names, log groups, alarms, the idle stop |
| `modules/private_bucket/` | | an encrypted, versioned bucket with no public access and TLS only |

Pinned: Terraform 1.17.0 (the image digest is in `infrastructure/aws/validate.sh`), AWS provider
`~> 6.0`. State lives in S3 with lockfile locking (`backend.hcl.example` in each root; the real
`backend.hcl` and `terraform.tfvars` are git-ignored and hold no secret). Secrets never pass
through Terraform: it knows the parameter names; `scripts/aws/init-secrets.sh` writes the values.

Trivy findings accepted on purpose, each with its reason and an expiry date:
`.trivyignore.yaml`.

Order: `bootstrap`, then `shared`, then `environments/acceptance` (it reads `shared`'s outputs
from its state); teardown in reverse, the backup bucket only once its locks expired
(`scripts/aws/empty-backup-bucket.sh`, docs/runbook.md). Terraform runs with the whole
`infrastructure` folder mounted: the user data reads `infrastructure/aws/host`.

```
sh infrastructure/aws/validate.sh        # from the repository root; no credentials needed
```
