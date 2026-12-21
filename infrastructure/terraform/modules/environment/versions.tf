terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition
  prefix    = "ada-${var.name}"
  tags      = { Project = "ada", Environment = var.name, ExpiresOn = var.expires_on }
  # Log groups and parameters of this environment.
  log_containers = "/ada/${var.name}/containers"
  log_host       = "/ada/${var.name}/host"
  parameters     = "/ada/${var.name}"
  namespace      = "ADA/${var.name}"
  host_files     = "${path.module}/../../../aws/host"
}

# Plans warn once the environment has outlived its expiry date (it should be destroyed).
check "not_expired" {
  assert {
    condition     = timecmp(plantimestamp(), "${var.expires_on}T23:59:59Z") < 0
    error_message = "The ${var.name} environment expired on ${var.expires_on}: destroy it (docs/runbook.md, Teardown)."
  }
}
