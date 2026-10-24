# Account-level resources the environments share (docs/aws.md): the GitHub OIDC provider and the
# deploy role, the ECR repositories, the cost budget, and Session Manager's session logging.
# Nothing here runs anything; the inventory in docs/runbook.md says what each costs and whether
# it is kept after the acceptance environment is destroyed (D17).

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
data "aws_partition" "current" {}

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

# --- GitHub Actions: OIDC, no stored keys --------------------------------------------------------

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "deploy_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    # Only jobs of this repository's protected GitHub environments (required reviewers).
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [for e in var.deploy_environments : "repo:${var.github_repository}:environment:${e}"]
    }
  }
}

# The release role: the workflow's release job (no reviewer) builds, pushes and scans images.
# It may push to and read from the four repositories (tags are immutable: a tag is never
# replaced) and nothing else; it cannot deploy.
data "aws_iam_policy_document" "release_trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:${var.github_repository}:environment:${var.release_environment}"]
    }
  }
}

data "aws_iam_policy_document" "release" {
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid = "EcrPushAndRead"
    actions = ["ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload", "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload", "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
    "ecr:DescribeImages"]
    resources = [for r in aws_ecr_repository.this : r.arn]
  }
}

resource "aws_iam_role" "release" {
  name                 = "ada-github-release"
  assume_role_policy   = data.aws_iam_policy_document.release_trust.json
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "release" {
  name   = "release"
  role   = aws_iam_role.release.id
  policy = data.aws_iam_policy_document.release.json
}

# The deploy role: the workflow's deploy job, after the owner's approval. It runs the deploy
# document on the environment's instances, which pull the images themselves (by digest).
data "aws_iam_policy_document" "deploy" {
  # Run Command with the deploy document only, on this project's instances only (by tag).
  statement {
    sid       = "DeployDocument"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:${data.aws_partition.current.partition}:ssm:${var.region}:${local.account}:document/ada-*-deploy"]
  }
  statement {
    sid       = "DeployInstances"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:${data.aws_partition.current.partition}:ec2:${var.region}:${local.account}:instance/*"]
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Project"
      values   = ["ada"]
    }
    condition {
      test     = "StringEquals"
      variable = "ssm:resourceTag/Environment"
      values   = var.deploy_environments
    }
  }
  statement {
    sid       = "DeployOutcome"
    actions   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ec2:DescribeInstances"]
    resources = ["*"]
  }
}

resource "aws_iam_role" "deploy" {
  name                 = "ada-github-deploy"
  assume_role_policy   = data.aws_iam_policy_document.deploy_trust.json
  max_session_duration = 3600

  lifecycle {
    precondition {
      condition     = !contains(var.deploy_environments, var.release_environment)
      error_message = "The release job's environment has no reviewer: it must never be able to deploy."
    }
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

# --- cost alerts (D13). AWS Budgets only notifies: it is not a spending cap. -------------------

resource "aws_budgets_budget" "monthly" {
  name         = "ada-monthly"
  budget_type  = "COST"
  limit_amount = var.monthly_budget_usd
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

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
