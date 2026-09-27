# infrastructure/terraform

Terraform for S3, ECR, IAM (instance role and GitHub OIDC role), EC2, security group,
CloudWatch log groups and SSM parameters (names only, never values). Remote state goes in
S3 with native lockfile locking. See ADR-017.

**Planned, not implemented yet.** To be validated in CI with `terraform fmt -check` and `terraform validate`, using the
official HashiCorp container, so no local Terraform install is required.
