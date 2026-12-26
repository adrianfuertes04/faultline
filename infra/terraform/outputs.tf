output "service_url" {
  value      = "https://${local.service_host}"
  depends_on = [google_cloud_run_v2_service.app]
}

output "cloud_sql_connection_name" {
  value = google_sql_database_instance.postgres.connection_name
}

output "artifact_registry_repo" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}
