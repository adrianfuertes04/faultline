# Deploy Faultline to Cloud Run

The default is a **public, disposable demo** in `europe-west1`. Anyone can
invoke it and read its history. Use sample data only. Local development needs
neither Google Cloud nor Terraform.

**Upgrading an existing PostgreSQL deployment?** Set `enable_cloud_sql = true`
and `allow_public_access = false` before the first plan. To retain the old
CPU and memory settings, also set `cpu_idle = false` and `memory_limit = "2Gi"`.
Review the plan for database deletions, public access and new GitHub trust.

## What costs money?

A lightly used demo can cost **~€0/month** within the shared free allowances.
Billing must be enabled. Traffic, outbound data, logs and storage can incur charges.

| Resource | Defaults and limits |
| --- | --- |
| [Cloud Run](https://cloud.google.com/run/pricing) | Request-based billing, 0–1 instances per revision, 1 vCPU and 1 GiB. Free monthly allowances include 2 million requests, 180,000 vCPU-seconds and 360,000 GiB-seconds. Scaling limits do not cap usage. |
| [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) | The first 0.5 GiB-month is free. [Cleanup](https://cloud.google.com/artifact-registry/docs/repositories/cleanup-policy) keeps the newest version per image and asynchronously deletes older versions after one day. Check actual storage after pushing. Even one large image can exceed the allowance. |
| History | SQLite lives at `/tmp/faultline/history.sqlite3` and disappears when the instance stops. The default provisions no Cloud SQL instance or database secret. |
| [Budget alerts](https://cloud.google.com/billing/docs/how-to/budgets) | Optional. Set `billing_account_id` for a EUR billing account to alert billing contacts at 50%, 90% and 100% of this project's €1 monthly budget. Change `monthly_budget_eur` in whole euros. Alerts can lag and do not stop spending. |

Faultline returns HTTP 202 before its worker finishes. With `cpu_idle = true`,
CPU can be throttled between requests. Keep the event stream open during a run.
Instance restarts can interrupt work even with persistent history.

## 1. Bootstrap the service once

Use Bash, Terraform 1.6+, Docker Buildx and the Google Cloud CLI. Choose a
billing-enabled project where you can enable APIs, create resources, push
images and grant IAM roles. Budget creation also needs billing permissions.
Run these commands from the repository root.

```bash
cd infra/terraform
export TF_VAR_project_id=my-project-id
export TF_VAR_region=europe-west1
export TF_VAR_github_repo=adrianfuertes04/faultline  # change to your exact owner/repo
export TF_VAR_image="$TF_VAR_region-docker.pkg.dev/$TF_VAR_project_id/faultline/api:latest"
# Optional EUR alerts
# export TF_VAR_billing_account_id=XXXXXX-XXXXXX-XXXXXX

gcloud auth login
gcloud auth application-default login
gcloud services enable serviceusage.googleapis.com cloudresourcemanager.googleapis.com \
  --project "$TF_VAR_project_id"

terraform init
terraform validate
# Cloud Run needs a pullable image before the first full apply.
terraform apply -target=google_artifact_registry_repository.images
gcloud auth configure-docker "$TF_VAR_region-docker.pkg.dev"
docker buildx build --platform linux/amd64 --push -t "$TF_VAR_image" ../..

terraform plan
terraform apply
curl -fsS "$(terraform output -raw service_url)/healthz"
```

Keep the same state and variable values for future plans. Store recurring
settings in an ignored `terraform.tfvars` or export them again. If your
organization blocks `allUsers`, set `allow_public_access = false` and use
[authenticated requests](https://cloud.google.com/run/docs/authenticating/developers).
Set `enable_github_oidc = false` to skip GitHub access entirely.

## 2. Configure keyless GitHub deployments

Terraform trusts OIDC tokens from `github_repo`. Only use a repository you
control and protect changes to its workflows. The deployer can update this
service, write to this image repository and act as `faultline-runtime`.
Terraform manages public access. No service account key is needed.

In **Settings → Secrets and variables → Actions → Variables**, add these
repository variables. Run the output commands from `infra/terraform`.

| Variable | Value |
| --- | --- |
| `GCP_PROJECT_ID` | The project ID used above |
| `GCP_REGION` | `europe-west1` or your selected region |
| `GCP_WIF_PROVIDER` | `terraform output -raw github_wif_provider` |
| `GCP_DEPLOYER_SA` | `terraform output -raw github_deployer_sa` |

Open **Actions → Deploy Faultline to Cloud Run → Run workflow** and select a
trusted branch. Leave `image_tag` at `latest` or choose a tag for this build.
The [workflow](../../.github/workflows/deploy-cloudrun.yml) runs only on manual
dispatch. It checks the existing public SQLite demo, builds and pushes the
image, deploys it, then reports the HTTPS URL and HTTP results for `/healthz`,
`/api/rca/demo` and `/metrics` in the run summary.

The CLI can warn that setting IAM failed when `--allow-unauthenticated`
repeats Terraform's existing grant. The workflow verifies the public binding
before deployment and tests anonymous access afterwards. If access fails,
check Terraform's `public_invoker` binding instead of granting the deployer admin.

The workflow sets the demo defaults and replaces the HTTPS host list on every
deployment. Keep `image` and `custom_https_hosts` aligned before applying
Terraform again. Use Terraform for private, SQL or other customized services.

## 3. Add a hostname (optional)

The default [Cloud Run URL](https://cloud.google.com/run/docs/triggering/https-request)
comes from `terraform output -raw service_url`. For a domain you control,
open **Cloud Run → Domain mappings**, verify ownership, map the hostname to
`faultline` and publish the DNS records Google provides. Wait for the HTTPS
certificate. [Cloud Run domain mapping](https://cloud.google.com/run/docs/mapping-custom-domains)
is available in `europe-west1` as a preview.

Set `custom_https_hosts = ["demo.example.com"]` in `terraform.tfvars` and
apply, or enter `demo.example.com` as `custom_https_host` on each workflow run.
Use the same procedure for a `.cloud.run` hostname if one has already been
assigned and routed to this service. Supply only the exact hostname. The
allowlist keeps the `.run.app` host and does not create DNS records.

## 4. Enable persistent PostgreSQL history (paid)

For multi-day history, set these values in `terraform.tfvars` before planning.

```hcl
enable_cloud_sql    = true
allow_public_access = false
enable_github_oidc  = false
```

```bash
terraform plan -var="enable_cloud_sql=true"
terraform apply -var="enable_cloud_sql=true"
terraform output -raw cloud_sql_connection_name
```

This creates Cloud SQL PostgreSQL 16 (`db-f1-micro` by default), a database
and user, a Secret Manager password and a [Cloud SQL socket](https://cloud.google.com/sql/docs/postgres/connect-run).
SQLite rows are not migrated. Protect state and saved plans because they
contain the password. Cloud SQL continues to incur charges when Cloud Run
scales to zero. Set `cpu_idle = false` if the worker needs CPU between requests
and account for [instance-based billing](https://cloud.google.com/run/docs/configuring/billing-settings).
Back up PostgreSQL before disabling SQL or destroying the deployment.
