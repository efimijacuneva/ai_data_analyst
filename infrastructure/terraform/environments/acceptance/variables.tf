variable "region" {
  description = "D1: eu-central-1 to start; configurable."
  type        = string
  default     = "eu-central-1"
}

variable "availability_zone" {
  description = "Confirm c7i-flex.large is offered there (aws ec2 describe-instance-type-offerings)."
  type        = string
  default     = "eu-central-1a"
}

variable "instance_type" {
  description = "D2. Changing it needs the owner's approval (the module only accepts approved types)."
  type        = string
  default     = "c7i-flex.large"
}

variable "state_bucket" {
  description = "The bootstrap stack's state bucket (to read the shared stack's outputs)."
  type        = string
}

variable "ami_id" {
  description = "Pinned Amazon Linux 2023 x86_64 AMI id for the region (G1)."
  type        = string
}

variable "expires_on" {
  description = "YYYY-MM-DD: the date by which the environment must be destroyed."
  type        = string
}

variable "compose_version" {
  type = string
}

variable "compose_sha256" {
  type = string
}

variable "admin_principal_arns" {
  description = "D16: the MFA-protected administrator identity actually used in the account."
  type        = list(string)
}

variable "restore_operator_principal_arns" {
  description = "Who may assume the restore role: IAM users (with MFA), or the Identity Center permission set's role ARN (wildcards allowed)."
  type        = list(string)
}

variable "restore_operator_identity" {
  description = "D16: iam_user_with_mfa or identity_center (what the account actually uses; confirmed at G1)."
  type        = string
  default     = "iam_user_with_mfa"
}

variable "alert_email" {
  description = "D18: supplied by the owner when required."
  type        = string
  default     = ""
}
