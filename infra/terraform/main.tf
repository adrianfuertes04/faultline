terraform {
  required_version = ">= 1.6"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

data "google_project" "current" {
  project_id = var.project_id
}

locals {
  service_host = "faultline-${data.google_project.current.number}.${var.region}.run.app"
}

resource "google_project_service" "api" {
  for_each = toset(concat(
    ["artifactregistry.googleapis.com", "iam.googleapis.com", "run.googleapis.com"],
    var.enable_cloud_sql ? ["secretmanager.googleapis.com", "sqladmin.googleapis.com"] : [],
    var.enable_github_oidc ? ["iamcredentials.googleapis.com", "sts.googleapis.com"] : [],
    var.billing_account_id != "" ? ["billingbudgets.googleapis.com"] : [],
  ))
  service            = each.key
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = "faultline"
  format        = "DOCKER"

  cleanup_policy_dry_run = false
  cleanup_policies {
    id     = "delete-after-one-day"
    action = "DELETE"
    condition {
      older_than = "86400s"
    }
  }
  cleanup_policies {
    id     = "keep-latest"
    action = "KEEP"
    most_recent_versions {
      keep_count = 1
    }
  }
  depends_on = [google_project_service.api["artifactregistry.googleapis.com"]]
}

resource "google_sql_database_instance" "postgres" {
  count            = var.enable_cloud_sql ? 1 : 0
  name             = "faultline"
  region           = var.region
  database_version = "POSTGRES_16"
  settings {
    edition = "ENTERPRISE"
    tier    = var.db_tier
  }
  depends_on = [google_project_service.api]
}

resource "google_sql_database" "history" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = "faultline"
  instance = google_sql_database_instance.postgres[0].name
}

resource "random_password" "db" {
  count   = var.enable_cloud_sql ? 1 : 0
  length  = 32
  special = false
}

resource "google_sql_user" "app" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = "faultline"
  instance = google_sql_database_instance.postgres[0].name
  password = random_password.db[0].result
}

resource "google_secret_manager_secret" "db_password" {
  count     = var.enable_cloud_sql ? 1 : 0
  secret_id = "faultline-db-password"
  replication {
    auto {}
  }
  depends_on = [google_project_service.api]
}

resource "google_secret_manager_secret_version" "db_password" {
  count       = var.enable_cloud_sql ? 1 : 0
  secret      = google_secret_manager_secret.db_password[0].id
  secret_data = random_password.db[0].result
}

resource "google_service_account" "app" {
  account_id = "faultline-runtime"
  depends_on = [google_project_service.api["iam.googleapis.com"]]
}

resource "google_project_iam_member" "sql_client" {
  count   = var.enable_cloud_sql ? 1 : 0
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = google_service_account.app.member

  depends_on = [google_project_service.api]
}

resource "google_secret_manager_secret_iam_member" "db_reader" {
  count     = var.enable_cloud_sql ? 1 : 0
  secret_id = google_secret_manager_secret.db_password[0].id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.app.member
}

resource "google_cloud_run_v2_service" "app" {
  name     = "faultline"
  location = var.region
  template {
    service_account = google_service_account.app.email
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }
    containers {
      image = var.image
      ports {
        container_port = 8080
      }
      resources {
        cpu_idle = var.cpu_idle
        limits   = { cpu = var.cpu_limit, memory = var.memory_limit }
      }
      startup_probe {
        initial_delay_seconds = 5
        timeout_seconds       = 3
        period_seconds        = 5
        failure_threshold     = 6
        http_get {
          path = "/healthz"
          port = 8080
          http_headers {
            name  = "Host"
            value = local.service_host
          }
        }
      }
      env {
        name  = "FAULTLINE_HTTPS_HOSTS"
        value = join(",", concat([local.service_host], var.custom_https_hosts))
      }
      dynamic "env" {
        for_each = var.enable_cloud_sql ? [] : [1]
        content {
          name  = "FAULTLINE_CLOUD_DEMO"
          value = "1"
        }
      }
      dynamic "env" {
        for_each = var.enable_cloud_sql ? [1] : []
        content {
          name  = "FAULTLINE_DATABASE_URL"
          value = "postgresql+psycopg://${google_sql_user.app[0].name}@/${google_sql_database.history[0].name}?host=/cloudsql/${google_sql_database_instance.postgres[0].connection_name}"
        }
      }
      # psycopg reads the password from libpq's environment.
      dynamic "env" {
        for_each = var.enable_cloud_sql ? [1] : []
        content {
          name = "PGPASSWORD"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.db_password[0].secret_id
              version = google_secret_manager_secret_version.db_password[0].version
            }
          }
        }
      }
      dynamic "volume_mounts" {
        for_each = var.enable_cloud_sql ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }
    dynamic "volumes" {
      for_each = var.enable_cloud_sql ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.postgres[0].connection_name]
        }
      }
    }
  }
  depends_on = [
    google_project_service.api["run.googleapis.com"],
    google_project_iam_member.sql_client,
    google_secret_manager_secret_iam_member.db_reader,
  ]
}

resource "google_cloud_run_v2_service_iam_member" "public_invoker" {
  count    = var.allow_public_access ? 1 : 0
  location = google_cloud_run_v2_service.app.location
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_iam_workload_identity_pool" "github" {
  count                     = var.enable_github_oidc ? 1 : 0
  workload_identity_pool_id = "faultline-github"
  depends_on                = [google_project_service.api]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count                              = var.enable_github_oidc ? 1 : 0
  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github-actions"
  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
  }
  attribute_condition = "assertion.repository == '${var.github_repo}'"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "deployer" {
  count      = var.enable_github_oidc ? 1 : 0
  account_id = "faultline-deployer"
  depends_on = [google_project_service.api["iam.googleapis.com"]]
}

resource "google_service_account_iam_member" "github" {
  count              = var.enable_github_oidc ? 1 : 0
  service_account_id = google_service_account.deployer[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/attribute.repository/${var.github_repo}"
}

resource "google_service_account_iam_member" "runtime_user" {
  count              = var.enable_github_oidc ? 1 : 0
  service_account_id = google_service_account.app.name
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.deployer[0].member
}

resource "google_cloud_run_v2_service_iam_member" "deployer" {
  count    = var.enable_github_oidc ? 1 : 0
  location = google_cloud_run_v2_service.app.location
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.developer"
  member   = google_service_account.deployer[0].member
}

resource "google_artifact_registry_repository_iam_member" "writer" {
  count      = var.enable_github_oidc ? 1 : 0
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.repository_id
  role       = "roles/artifactregistry.writer"
  member     = google_service_account.deployer[0].member
}

resource "google_billing_budget" "monthly_cap" {
  count           = var.billing_account_id != "" ? 1 : 0
  billing_account = var.billing_account_id
  display_name    = "Faultline monthly spending"
  budget_filter {
    projects        = ["projects/${data.google_project.current.number}"]
    calendar_period = "MONTH"
  }
  amount {
    specified_amount {
      currency_code = "EUR"
      units         = tostring(var.monthly_budget_eur)
    }
  }
  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
  }
  depends_on = [google_project_service.api]
}
