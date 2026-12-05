variable "name" {
  description = "Environment name (the Environment tag, the /ada/<name>/ parameter and log paths)."
  type        = string
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name))
    error_message = "name is lower-case letters, digits and dashes."
  }
}

variable "region" {
  type = string
}

variable "availability_zone" {
  description = "The one AZ of the subnet (confirm the instance type is offered there)."
  type        = string
}

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/24"
}

variable "instance_type" {
  description = "D2: c7i-flex.large (x86, 2 vCPU, 4 GiB); confirm Free-plan eligibility in the account first."
  type        = string
  default     = "c7i-flex.large"
}

variable "allowed_instance_types" {
  description = "D12: the instance type may only be one of these; another size needs the owner's approval and an edit here."
  type        = list(string)
  default     = ["c7i-flex.large"]
}

variable "ami_id" {
  description = "Pinned Amazon Linux 2023 x86_64 AMI (from /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64)."
  type        = string
  validation {
    condition     = can(regex("^ami-[0-9a-f]{8,17}$", var.ami_id))
    error_message = "ami_id is an AMI id."
  }
}

variable "root_volume_gib" {
  type    = number
  default = 30
}

variable "max_lifetime_hours" {
  description = "D12: the instance stops itself this long after every boot unless extended (ada-extend)."
  type        = number
  default     = 8
  validation {
    condition     = var.max_lifetime_hours >= 1 && var.max_lifetime_hours <= 24
    error_message = "max_lifetime_hours is 1 to 24."
  }
}

variable "expires_on" {
  description = "YYYY-MM-DD after which the instance stops shortly after every boot and plans warn: destroy the environment."
  type        = string
  validation {
    condition     = can(regex("^\\d{4}-\\d{2}-\\d{2}$", var.expires_on))
    error_message = "expires_on is YYYY-MM-DD."
  }
}

variable "compose_version" {
  description = "Docker Compose plugin release installed on the host, e.g. v5.6.1 (pinned)."
  type        = string
  validation {
    condition     = can(regex("^v\\d+\\.\\d+\\.\\d+$", var.compose_version))
    error_message = "compose_version is vX.Y.Z."
  }
}

variable "compose_sha256" {
  description = "SHA-256 of that release's docker-compose-linux-x86_64, from its official release page (G1)."
  type        = string
  validation {
    condition     = can(regex("^[0-9a-f]{64}$", var.compose_sha256))
    error_message = "compose_sha256 is 64 hexadecimal digits."
  }
}

variable "registry" {
  description = "ECR registry host (the shared stack's output)."
  type        = string
}

variable "repository_arns" {
  description = "The ECR repositories the instance pulls from (the shared stack's output)."
  type        = list(string)
}

variable "session_log_group" {
  description = "Session Manager's log group (the shared stack's output)."
  type        = string
  default     = "/ada/ssm-sessions"
}

variable "admin_principal_arns" {
  description = "D16: the administrator identities that may change the backup bucket's protection, as aws:PrincipalArn sees them: an IAM user (arn:aws:iam::<account>:user/<name>), a role (for IAM Identity Center: arn:aws:iam::<account>:role/aws-reserved/sso.amazonaws.com/<region>/AWSReservedSSO_<permission set>_*; for the new AWS sign-in: the project's role, its path included, e.g. arn:aws:iam::<account>:role/managed/AccountFullAccessRole), or the account root. Never an sts:assumed-role session ARN (it never matches). A wrong value locks everyone but the root user out of those changes."
  type        = list(string)
  validation {
    condition     = length(var.admin_principal_arns) > 0
    error_message = "At least one administrator is needed."
  }
  validation {
    condition     = alltrue([for arn in var.admin_principal_arns : can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(root|user/.+|role/.+)$", arn))])
    error_message = "Administrators are IAM principal ARNs (root, user/..., role/...), never arn:aws:sts::...:assumed-role/... sessions."
  }
}

variable "restore_operator_identity" {
  description = "D16: how the restore operator signs in: iam_user_with_mfa (the role requires aws:MultiFactorAuthPresent), identity_center (the role trusts the permission set's role; Identity Center enforces MFA) or sign_in_role (the role trusts the role the new AWS sign-in gives the operator; MFA is the sign-in's)."
  type        = string
  default     = "iam_user_with_mfa"
  validation {
    condition     = contains(["iam_user_with_mfa", "identity_center", "sign_in_role"], var.restore_operator_identity)
    error_message = "restore_operator_identity is iam_user_with_mfa, identity_center or sign_in_role."
  }
}

variable "restore_operator_principal_arns" {
  description = "Who may assume the restore role: IAM users (iam_user_with_mfa), or the role ARN the operator signs in through, wildcards allowed (identity_center: the permission set's role; sign_in_role: the project's role, its path included)."
  type        = list(string)
  validation {
    condition     = length(var.restore_operator_principal_arns) > 0 && alltrue([for arn in var.restore_operator_principal_arns : can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(user|role)/.+$", arn))])
    error_message = "Restore operators are IAM user or role ARNs (never sts:assumed-role sessions)."
  }
}

variable "log_retention_days" {
  description = "D7: 7 days in acceptance."
  type        = number
  default     = 7
}

variable "backup_lock_days" {
  description = "D6: Object Lock default retention of backups (1 day in acceptance)."
  type        = number
  default     = 1
}

variable "backup_expire_days" {
  description = "Backups expire after this many days (after their lock)."
  type        = number
  default     = 35
}

variable "alert_email" {
  description = "D18: the SNS alert subscription (the owner confirms it). Empty: no subscription."
  type        = string
  default     = ""
}
