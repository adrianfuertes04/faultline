# Optional Google Cloud deployment

The local lab works without Terraform. This module deploys the replay container to
an IAM-protected Cloud Run service, connects it to PostgreSQL 16 over a
[Cloud SQL socket](https://cloud.google.com/sql/docs/postgres/connect-run),
and creates a Docker repository and a Secret Manager password. Cloud SQL and
[instance-based Cloud Run billing](https://cloud.google.com/run/docs/configuring/billing-settings)
incur charges. A single worker handles background runs, which can be interrupted
when the instance restarts.

Use Terraform 1.6+, a billing-enabled project and Application Default Credentials
(`gcloud auth application-default login`). The deployer needs permission to
enable APIs, provision the resources and grant IAM roles. Protect Terraform
state and saved plans because they contain the database password.

From this directory, set the project ID and an image URI that Cloud Run can pull.
Build the image from this checkout so it accepts the configured
[Cloud Run hostname](https://cloud.google.com/run/docs/triggering/https-request#deterministic).

```sh
export TF_VAR_project_id=my-project
export TF_VAR_image="europe-west1-docker.pkg.dev/$TF_VAR_project_id/faultline/api:v1"
terraform init

# Only for the first push to the new repository
terraform apply -target=google_artifact_registry_repository.images
gcloud auth configure-docker europe-west1-docker.pkg.dev
docker buildx build --platform linux/amd64 --push -t "$TF_VAR_image" ../..

terraform plan
terraform apply
```

Skip the repository bootstrap and build if the image is already published.
Use the `service_url` output with an [authenticated request](https://cloud.google.com/run/docs/authenticating/developers).
The defaults are `europe-west1` and `db-f1-micro`.
