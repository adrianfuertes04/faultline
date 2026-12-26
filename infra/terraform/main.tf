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
  for_each = toset([
    "artifactregistry.googleapis.com",
    "iam.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "sqladmin.googleapis.com",
  ])
  service            = each.key
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = "faultline"
  format        = "DOCKER"
  depends_on    = [google_project_service.api["artifactregistry.googleapis.com"]]
}

resource "google_sql_database_instance" "postgres" {
  name             = "faultline"
  region           = var.region
  database_version = "POSTGRES_16"
  settings {
    edition = "ENTERPRISE"
    tier    = var.db_tier
  }
  depends_on = [google_project_service.api["sqladmin.googleapis.com"]]
}

resource "google_sql_database" "history" {
  name     = "faultline"
  instance = google_sql_database_instance.postgres.name
}

resource "random_password" "db" {
  length  = 32
  special = false
}

resource "google_sql_user" "app" {
  name     = "faultline"
  instance = google_sql_database_instance.postgres.name
  password = random_password.db.result
}

resource "google_secret_manager_secret" "db_password" {
  secret_id = "faultline-db-password"
  replication {
    auto {}
  }
  depends_on = [google_project_service.api["secretmanager.googleapis.com"]]
}

resource "google_secret_manager_secret_version" "db_password" {
  secret      = google_secret_manager_secret.db_password.id
  secret_data = random_password.db.result
}

resource "google_service_account" "app" {
  account_id = "faultline-runtime"
  depends_on = [google_project_service.api["iam.googleapis.com"]]
}

resource "google_project_iam_member" "sql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = google_service_account.app.member
}

resource "google_secret_manager_secret_iam_member" "db_reader" {
  secret_id = google_secret_manager_secret.db_password.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.app.member
}

resource "google_cloud_run_v2_service" "app" {
  name     = "faultline"
  location = var.region
  template {
    service_account = google_service_account.app.email
    # Faultline uses a single in-process worker and returns 202 before it finishes.
    scaling {
      max_instance_count = 1
    }
    containers {
      image = var.image
      ports {
        container_port = 8731
      }
      resources {
        cpu_idle = false
        limits   = { cpu = "1", memory = "2Gi" }
      }
      env {
        name  = "FAULTLINE_HTTPS_HOST"
        value = local.service_host
      }
      env {
        name  = "FAULTLINE_DATABASE_URL"
        value = "postgresql+psycopg://${google_sql_user.app.name}@/${google_sql_database.history.name}?host=/cloudsql/${google_sql_database_instance.postgres.connection_name}"
      }
      # psycopg reads the password from libpq's environment.
      env {
        name = "PGPASSWORD"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.db_password.secret_id
            version = google_secret_manager_secret_version.db_password.version
          }
        }
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.postgres.connection_name]
      }
    }
  }
  depends_on = [
    google_project_service.api["run.googleapis.com"],
    google_project_iam_member.sql_client,
    google_secret_manager_secret_iam_member.db_reader,
  ]
}
