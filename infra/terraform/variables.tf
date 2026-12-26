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

variable "db_tier" {
  description = "Cloud SQL PostgreSQL Enterprise machine tier."
  type        = string
  default     = "db-f1-micro"
}
