variable "name" {
  description = "Globally unique bucket name."
  type        = string
}

variable "tags" {
  description = "Tags for the bucket."
  type        = map(string)
  default     = {}
}

variable "force_destroy" {
  description = "Let `terraform destroy` delete the objects too (never for locked backups)."
  type        = bool
  default     = false
}

variable "object_lock_days" {
  description = "Default Object Lock retention in days; 0 = no Object Lock (it can only be enabled at creation)."
  type        = number
  default     = 0
}

variable "object_lock_mode" {
  description = "GOVERNANCE (a principal with s3:BypassGovernanceRetention can still delete) or COMPLIANCE (nobody can)."
  type        = string
  default     = "GOVERNANCE"
  validation {
    condition     = contains(["GOVERNANCE", "COMPLIANCE"], var.object_lock_mode)
    error_message = "object_lock_mode is GOVERNANCE or COMPLIANCE."
  }
}

variable "expire_current_days" {
  description = "Expire current object versions after this many days (0 = never)."
  type        = number
  default     = 0
}

variable "expire_noncurrent_days" {
  description = "Remove previous object versions after this many days."
  type        = number
  default     = 30
}

variable "policy_documents" {
  description = "JSON policy documents merged into the bucket policy (besides TLS-only)."
  type        = list(string)
  default     = []
}
