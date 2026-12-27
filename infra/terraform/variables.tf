variable "project_id" {
  description = "Google Cloud project ID."
  type        = string
}

variable "region" {
  description = "Region for Cloud Run, Cloud SQL and Artifact Registry."
  type        = string
  default     = "europe-west1"
}

variable "image" {
  description = "Full URI of a published Faultline container image, including a tag or digest."
  type        = string
}

variable "cpu_idle" {
  description = "Throttle CPU outside requests for request-based Cloud Run billing."
  type        = bool
  default     = true
}

variable "cpu_limit" {
  description = "Cloud Run vCPU limit per instance."
  type        = string
  default     = "1"
}

variable "memory_limit" {
  description = "Cloud Run memory limit per instance."
  type        = string
  default     = "1Gi"
}

variable "allow_public_access" {
  description = "Grant allUsers permission to invoke the service."
  type        = bool
  default     = true
}

variable "custom_https_hosts" {
  description = "Additional exact HTTPS hostnames already mapped to this service."
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for host in var.custom_https_hosts :
      length(host) <= 253 && can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?[.])+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", host))
    ])
    error_message = "Use lowercase DNS hostnames without schemes, ports, paths or wildcards."
  }
}

variable "enable_cloud_sql" {
  description = "Provision paid Cloud SQL PostgreSQL and Secret Manager instead of ephemeral SQLite."
  type        = bool
  default     = false
}

variable "db_tier" {
  description = "Cloud SQL PostgreSQL Enterprise machine tier."
  type        = string
  default     = "db-f1-micro"
}

variable "enable_github_oidc" {
  description = "Allow GitHub Actions to deploy through Workload Identity Federation."
  type        = bool
  default     = true
}

variable "github_repo" {
  description = "Exact GitHub owner/repository allowed to impersonate the deployer."
  type        = string
  default     = "adrianfuertes04/faultline"

  validation {
    condition     = can(regex("^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", var.github_repo))
    error_message = "Use the GitHub owner/repository name, without a URL."
  }
}

variable "billing_account_id" {
  description = "EUR billing account ID (XXXXXX-XXXXXX-XXXXXX). Leave empty to skip budget alerts."
  type        = string
  default     = ""
}

variable "monthly_budget_eur" {
  description = "Monthly project budget for alerts in whole euros. Alerts do not stop spending."
  type        = number
  default     = 1

  validation {
    condition     = var.monthly_budget_eur > 0 && floor(var.monthly_budget_eur) == var.monthly_budget_eur
    error_message = "Enter a positive whole number of euros."
  }
}
