variable "region" {
  description = "AWS region (D1): the account's project region, eu-north-1 (Stockholm); configurable."
  type        = string
  default     = "eu-north-1"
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
