# The instance role (docs/aws.md, "IAM"). Shared by every container that can reach the instance
# metadata service, which the host's IMDS guard limits to api, worker, mlflow and the backup job.
# Nothing in it can read, delete or unlock a backup.

data "aws_iam_policy_document" "instance_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "instance" {
  statement {
    sid       = "AppData"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
    resources = ["${module.app_bucket.arn}/datasets/*"]
  }
  statement {
    sid       = "MlflowArtifacts"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"]
    resources = ["${module.app_bucket.arn}/mlflow/*"]
  }
  # Listing and HeadBucket (the API's readiness check); the bucket holds only datasets/ and mlflow/.
  statement {
    sid       = "AppBucket"
    actions   = ["s3:ListBucket"]
    resources = [module.app_bucket.arn]
  }
  statement {
    sid       = "BackupsAddOnly"
    actions   = ["s3:PutObject"]
    resources = ["${module.backup_bucket.arn}/postgres/*"]
  }
  # Explicit: whatever is granted later, nothing but adding objects on the backup bucket.
  statement {
    sid         = "BackupsNothingElse"
    effect      = "Deny"
    not_actions = ["s3:PutObject"]
    resources   = [module.backup_bucket.arn, "${module.backup_bucket.arn}/*"]
  }
  statement {
    sid       = "NoVersionDeletes"
    effect    = "Deny"
    actions   = ["s3:DeleteObjectVersion", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrLogin"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    sid       = "EcrPull"
    actions   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"]
    resources = var.repository_arns
  }
  statement {
    sid     = "Logs"
    actions = ["logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"]
    resources = [
      "${aws_cloudwatch_log_group.containers.arn}:*",
      "${aws_cloudwatch_log_group.host.arn}:*",
      "arn:${local.partition}:logs:${var.region}:${local.account}:log-group:${var.session_log_group}:*",
    ]
  }
  # Session Manager checks the log group before streaming a session to it.
  statement {
    sid       = "SessionLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["*"]
  }
  statement {
    sid       = "Metrics"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = [local.namespace]
    }
  }
  # Its own settings and secrets only (SecureString with the AWS-managed aws/ssm key, which SSM
  # decrypts for principals of the account; no KMS grant needed: checked at the pre-flight).
  statement {
    sid     = "Parameters"
    actions = ["ssm:GetParametersByPath", "ssm:GetParameters", "ssm:GetParameter"]
    resources = [
      "arn:${local.partition}:ssm:${var.region}:${local.account}:parameter${local.parameters}",
      "arn:${local.partition}:ssm:${var.region}:${local.account}:parameter${local.parameters}/*",
    ]
  }
  # The SSM agent: Session Manager and Run Command. A minimal set instead of the managed
  # AmazonSSMManagedInstanceCore, which also reads every parameter of the account (pre-flight
  # checks both still work).
  statement {
    sid = "SsmAgent"
    actions = ["ssm:UpdateInstanceInformation", "ssm:ListInstanceAssociations",
      "ssm:UpdateInstanceAssociationStatus", "ssm:DescribeAssociation", "ssm:GetDocument",
      "ssm:DescribeDocument", "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel",
      "ssmmessages:OpenControlChannel", "ssmmessages:OpenDataChannel", "ec2messages:AcknowledgeMessage",
      "ec2messages:DeleteMessage", "ec2messages:FailMessage", "ec2messages:GetEndpoint",
    "ec2messages:GetMessages", "ec2messages:SendReply"]
    resources = ["*"]
  }
}

resource "aws_iam_role" "instance" {
  name               = "${local.prefix}-instance"
  assume_role_policy = data.aws_iam_policy_document.instance_trust.json
  tags               = local.tags
}

resource "aws_iam_role_policy" "instance" {
  name   = "instance"
  role   = aws_iam_role.instance.id
  policy = data.aws_iam_policy_document.instance.json
}

resource "aws_iam_instance_profile" "instance" {
  name = "${local.prefix}-instance"
  role = aws_iam_role.instance.name
  tags = local.tags
}

# --- the restore operator: a person, with MFA, reading backups (and nothing else) -------------
# D16: whatever identity the account has. An IAM user signs in with MFA and assumes the role
# with it (aws:MultiFactorAuthPresent is true in that request). IAM Identity Center enforces MFA
# at its own sign-in, and its role sessions never carry that key: the trust then names the
# permission set's role (aws-reserved/sso.amazonaws.com/...) instead, and the MFA requirement
# is Identity Center's (checked in its settings before G1). The new AWS sign-in (`aws login`,
# Free plan projects) works the same way: its sessions are of the project's role
# (role/managed/AccountFullAccessRole), which the trust names, and MFA is the sign-in's.

data "aws_iam_policy_document" "restore_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = var.restore_operator_identity == "iam_user_with_mfa" ? var.restore_operator_principal_arns : ["arn:${local.partition}:iam::${local.account}:root"]
    }
    dynamic "condition" {
      for_each = var.restore_operator_identity == "iam_user_with_mfa" ? [1] : []
      content {
        test     = "Bool"
        variable = "aws:MultiFactorAuthPresent"
        values   = ["true"]
      }
    }
    dynamic "condition" {
      for_each = var.restore_operator_identity == "iam_user_with_mfa" ? [] : [1]
      content {
        test     = "ArnLike"
        variable = "aws:PrincipalArn"
        values   = var.restore_operator_principal_arns
      }
    }
  }
}

data "aws_iam_policy_document" "restore" {
  statement {
    actions   = ["s3:ListBucket", "s3:ListBucketVersions"]
    resources = [module.backup_bucket.arn]
  }
  statement {
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${module.backup_bucket.arn}/*"]
  }
}

resource "aws_iam_role" "restore" {
  name                 = "${local.prefix}-backup-restore"
  assume_role_policy   = data.aws_iam_policy_document.restore_trust.json
  max_session_duration = 3600
  tags                 = local.tags
}

resource "aws_iam_role_policy" "restore" {
  name   = "restore"
  role   = aws_iam_role.restore.id
  policy = data.aws_iam_policy_document.restore.json
}
