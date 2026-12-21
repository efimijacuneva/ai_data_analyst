# Account-level resources the environments share (docs/aws.md): the ECR repositories, the cost
# budget, and Session Manager's session logging. Nothing here runs anything; the inventory in
# docs/runbook.md says what each costs and whether it is kept after the acceptance environment is
# destroyed (D17). No CI identity: the owner releases and deploys from the laptop with their own
# short-lived `aws login` session (ADR-037; the account's plan refuses IAM OIDC providers).

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {
    key          = "shared/terraform.tfstate"
    use_lockfile = true
    encrypt      = true
    # bucket and region: -backend-config=backend.hcl (backend.hcl.example)
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "ada", Environment = "shared", ManagedBy = "terraform" }
  }
}

data "aws_caller_identity" "current" {}

locals {
  account = data.aws_caller_identity.current.account_id
  repositories = ["ai-data-analyst-backend", "ai-data-analyst-frontend", "ai-data-analyst-mlflow",
  "ai-data-analyst-host"]
}

# --- ECR: immutable tags, scanned on push (basic scanning, no charge), old images expire ---------

resource "aws_ecr_repository" "this" {
  for_each             = toset(local.repositories)
  name                 = each.value
  image_tag_mutability = "IMMUTABLE"
  force_delete         = var.ecr_force_delete
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "AES256"
  }
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each   = aws_ecr_repository.this
  repository = each.value.name
  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Untagged images go after a day"
        selection    = { tagStatus = "untagged", countType = "sinceImagePushed", countUnit = "days", countNumber = 1 }
        action       = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Keep the newest releases only"
        selection    = { tagStatus = "tagged", tagPrefixList = ["sha-"], countType = "imageCountMoreThan", countNumber = var.ecr_keep_releases }
        action       = { type = "expire" }
      },
    ]
  })
}

# --- cost alerts (D13). AWS Budgets only notifies: it is not a spending cap. -------------------

resource "aws_budgets_budget" "monthly" {
  name         = "ada-monthly"
  budget_type  = "COST"
  limit_amount = var.monthly_budget_usd
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # Usage before credits: AWS subtracts credits by default, so on an account whose credits pay
  # the bill the budget would read $0 and never alert while the credits run down.
  cost_types {
    include_credit = false
  }

  dynamic "notification" {
    for_each = var.alert_email == "" ? [] : var.budget_alert_usd
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "ABSOLUTE_VALUE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alert_email]
    }
  }
  dynamic "notification" {
    for_each = var.alert_email == "" ? [] : [100]
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      notification_type          = "FORECASTED"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

# --- Session Manager: shell sessions logged to CloudWatch (port forwarding is not logged) ----

resource "aws_cloudwatch_log_group" "sessions" {
  name              = "/ada/ssm-sessions"
  retention_in_days = var.log_retention_days
}

resource "aws_ssm_document" "session_preferences" {
  name            = "SSM-SessionManagerRunShell"
  document_type   = "Session"
  document_format = "JSON"
  content = jsonencode({
    schemaVersion = "1.0"
    description   = "Session Manager preferences: shell sessions logged to CloudWatch Logs"
    sessionType   = "Standard_Stream"
    inputs = {
      cloudWatchLogGroupName      = aws_cloudwatch_log_group.sessions.name
      cloudWatchEncryptionEnabled = false
      cloudWatchStreamingEnabled  = true
      s3BucketName                = ""
      kmsKeyId                    = ""
      runAsEnabled                = false
      idleSessionTimeout          = "20"
      maxSessionDuration          = "120"
    }
  })
}
