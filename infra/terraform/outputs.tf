output "service_url" {
  value      = "https://${local.service_host}"
  depends_on = [google_cloud_run_v2_service.app]
}

output "service_host" {
  value = local.service_host
}

output "artifact_registry_repo" {
  value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "github_wif_provider" {
  value = var.enable_github_oidc ? google_iam_workload_identity_pool_provider.github[0].name : null
}

output "github_deployer_sa" {
  value = var.enable_github_oidc ? google_service_account.deployer[0].email : null
}

output "cloud_sql_connection_name" {
  value = var.enable_cloud_sql ? google_sql_database_instance.postgres[0].connection_name : null
}
