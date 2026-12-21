# The Terraform state bucket, created once with local state (docs/runbook.md, "First apply").
# Everything else keeps its state in this bucket, locked with S3's native lock file.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ada", Environment = "shared", ManagedBy = "terraform" }
  }
}

variable "region" {
  description = "AWS region (D1): the account's project region, eu-north-1 (Stockholm); configurable."
  type        = string
  default     = "eu-north-1"
}

variable "state_bucket_name" {
  description = "Globally unique name of the state bucket, e.g. ada-terraform-state-<account id>."
  type        = string
}

module "state" {
  source                 = "../modules/private_bucket"
  name                   = var.state_bucket_name
  expire_noncurrent_days = 30
}

output "state_bucket" {
  value = module.state.id
}
