variable "aws_profile" {
  description = "Locally authenticated AWS profile; SSO credentials are not Terraform inputs."
  type        = string
}

variable "aws_region" {
  description = "AWS region for this deployment."
  type        = string
  default     = "us-east-1"
}

variable "expected_account_id" {
  description = "Required deployment account allowlist; refuses credentials for another account."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_account_id))
    error_message = "expected_account_id must be the confirmed 12-digit AWS account ID."
  }
}

variable "project_name" {
  description = "Prefix for this pipeline's AWS resources."
  type        = string
  default     = "mock-lambda-s3"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,39}$", var.project_name))
    error_message = "Use 3-40 lowercase letters, digits, or hyphens, starting with a letter."
  }
}

variable "files_per_minute" {
  description = "How many files to write every minute."
  type        = number
  default     = 30

  validation {
    condition     = var.files_per_minute >= 1 && var.files_per_minute <= 3000 && floor(var.files_per_minute) == var.files_per_minute
    error_message = "Use a whole number from 1 to 3000."
  }
}

variable "rows_per_file" {
  description = "How many rows each file has. 1,000 rows are about 0.1 MB."
  type        = number
  default     = 1000

  validation {
    condition     = var.rows_per_file >= 2 && var.rows_per_file <= 150000 && floor(var.rows_per_file) == var.rows_per_file
    error_message = "Use a whole number from 2 to 150000."
  }
}

variable "stop_at" {
  description = "Write files until this UTC time, such as 2027-01-31T18:00:00Z. Leave empty to write none."
  type        = string
  default     = ""

  validation {
    condition     = var.stop_at == "" || can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$", var.stop_at))
    error_message = "Use a UTC time such as 2027-01-31T18:00:00Z, or leave it empty."
  }
}
