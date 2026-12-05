# The private acceptance environment (docs/aws.md, docs/runbook.md): one c7i-flex.large in
# the account's region (eu-north-1), no inbound rule, SSM-only access. Plan and apply are run by
# the owner, by hand, after G1 and G2 (D4); never by CI.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {
    key          = "acceptance/terraform.tfstate"
    use_lockfile = true
    encrypt      = true
    # bucket and region: -backend-config=backend.hcl (backend.hcl.example)
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ada", Environment = "acceptance", ManagedBy = "terraform" }
  }
}

data "terraform_remote_state" "shared" {
  backend = "s3"
  config = {
    bucket = var.state_bucket
    key    = "shared/terraform.tfstate"
    region = var.region
  }
}

module "environment" {
  source = "../../modules/environment"

  name                            = "acceptance"
  region                          = var.region
  availability_zone               = var.availability_zone
  instance_type                   = var.instance_type
  ami_id                          = var.ami_id
  max_lifetime_hours              = 8
  expires_on                      = var.expires_on
  compose_version                 = var.compose_version
  compose_sha256                  = var.compose_sha256
  registry                        = data.terraform_remote_state.shared.outputs.registry
  repository_arns                 = values(data.terraform_remote_state.shared.outputs.repository_arns)
  session_log_group               = data.terraform_remote_state.shared.outputs.session_log_group
  admin_principal_arns            = var.admin_principal_arns
  restore_operator_principal_arns = var.restore_operator_principal_arns
  restore_operator_identity       = var.restore_operator_identity
  log_retention_days              = 7
  backup_lock_days                = 1
  alert_email                     = var.alert_email
}

output "instance_id" {
  value = module.environment.instance_id
}

output "app_bucket" {
  value = module.environment.app_bucket
}

output "backup_bucket" {
  value = module.environment.backup_bucket
}

output "restore_role_arn" {
  value = module.environment.restore_role_arn
}

output "deploy_document" {
  value = module.environment.deploy_document
}

output "ops_document" {
  value = module.environment.ops_document
}
