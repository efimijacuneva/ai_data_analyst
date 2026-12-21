# The application bucket (datasets, job documents, MLflow artifacts) and the backup bucket
# (docs/aws.md, "Backups"), separate, both private, versioned and TLS-only.

locals {
  app_bucket_arn    = "arn:${local.partition}:s3:::${local.prefix}-app-${local.account}"
  backup_bucket_arn = "arn:${local.partition}:s3:::${local.prefix}-backups-${local.account}"
}

data "aws_iam_policy_document" "app_bucket" {
  # The instance role through the VPC endpoint only: its credentials are useless elsewhere.
  statement {
    sid       = "InstanceRoleThroughTheVpcEndpointOnly"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [local.app_bucket_arn, "${local.app_bucket_arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.instance.arn]
    }
    condition {
      test     = "StringNotEquals"
      variable = "aws:SourceVpce"
      values   = [aws_vpc_endpoint.s3.id]
    }
  }
}

module "app_bucket" {
  source                 = "../private_bucket"
  name                   = "${local.prefix}-app-${local.account}"
  tags                   = local.tags
  force_destroy          = true # acceptance data is disposable (D17 inventory)
  expire_noncurrent_days = 30
  policy_documents       = [data.aws_iam_policy_document.app_bucket.json]
}

data "aws_iam_policy_document" "backup_bucket" {
  # Server-enforced conditional writes: a PutObject or CompleteMultipartUpload without
  # If-None-Match is refused, so no object is ever replaced (the AWS-documented pattern; the
  # multipart steps that cannot carry the header are exempted by s3:ObjectCreationOperation).
  statement {
    sid       = "DenyWritesWithoutIfNoneMatch"
    effect    = "Deny"
    actions   = ["s3:PutObject"]
    resources = ["${local.backup_bucket_arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Null"
      variable = "s3:if-none-match"
      values   = ["true"]
    }
    condition {
      test     = "Bool"
      variable = "s3:ObjectCreationOperation"
      values   = ["true"]
    }
  }
  # Deleting, unlocking or changing the protection: the administrators only (D16).
  statement {
    sid    = "DenyDeletesAndProtectionChanges"
    effect = "Deny"
    actions = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention",
      "s3:PutObjectRetention", "s3:PutObjectLegalHold", "s3:PutBucketObjectLockConfiguration",
    "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy"]
    resources = [local.backup_bucket_arn, "${local.backup_bucket_arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "ArnNotLike"
      variable = "aws:PrincipalArn"
      values   = var.admin_principal_arns
    }
  }
  # Reading backups: the restore operator (with MFA) and the administrators only.
  statement {
    sid       = "DenyReadsButRestore"
    effect    = "Deny"
    actions   = ["s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"]
    resources = [local.backup_bucket_arn, "${local.backup_bucket_arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "ArnNotLike"
      variable = "aws:PrincipalArn"
      values   = concat([aws_iam_role.restore.arn], var.admin_principal_arns)
    }
  }
  statement {
    sid       = "InstanceRoleThroughTheVpcEndpointOnly"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [local.backup_bucket_arn, "${local.backup_bucket_arn}/*"]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:PrincipalArn"
      values   = [aws_iam_role.instance.arn]
    }
    condition {
      test     = "StringNotEquals"
      variable = "aws:SourceVpce"
      values   = [aws_vpc_endpoint.s3.id]
    }
  }
}

module "backup_bucket" {
  source = "../private_bucket"
  name   = "${local.prefix}-backups-${local.account}"
  tags   = local.tags
  # D6: GOVERNANCE, 1 day in acceptance. Locked versions block deletion until they expire
  # (or an administrator bypasses the governance lock): docs/runbook.md, "Teardown".
  object_lock_days       = var.backup_lock_days
  object_lock_mode       = "GOVERNANCE"
  force_destroy          = false
  expire_current_days    = var.backup_expire_days
  expire_noncurrent_days = 7
  policy_documents       = [data.aws_iam_policy_document.backup_bucket.json]
}
