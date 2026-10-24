variable "region" {
  description = "AWS region (D1: eu-central-1 to start; configurable)."
  type        = string
  default     = "eu-central-1"
}

variable "github_repository" {
  description = "owner/name of the GitHub repository whose deploy workflow may assume the deploy role."
  type        = string
  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository is owner/name."
  }
}

variable "release_environment" {
  description = "The GitHub environment of the deploy workflow's release job (no reviewer; branch rules restrict it): the only one the release role trusts."
  type        = string
  default     = "acceptance-release"
}

variable "deploy_environments" {
  description = "GitHub environments (with required reviewers) allowed to deploy; their instances carry the same Environment tag."
  type        = list(string)
  default     = ["acceptance"]
}

variable "ecr_keep_releases" {
  description = "Tagged releases kept per repository (older ones expire)."
  type        = number
  default     = 10
}

variable "ecr_force_delete" {
  description = "Let `terraform destroy` delete repositories that still hold images (D17: decided at teardown)."
  type        = bool
  default     = false
}

variable "monthly_budget_usd" {
  description = "Monthly cost budget (D13). Alerts only; AWS does not stop spending at it."
  type        = string
  default     = "10"
}

variable "budget_alert_usd" {
  description = "Actual-cost alert thresholds in USD (D13)."
  type        = list(number)
  default     = [2, 5, 8]
}

variable "alert_email" {
  description = "Where budget alerts go (D18: supplied and confirmed by the owner). Empty: no notification."
  type        = string
  default     = ""
}

variable "log_retention_days" {
  description = "Retention of the session logs (D7)."
  type        = number
  default     = 7
}
