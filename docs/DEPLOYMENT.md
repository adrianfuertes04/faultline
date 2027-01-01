# Deployment, API & Operations Guide

Faultline runs locally with zero cloud dependencies, scales up to a full Docker Compose observability stack (PostgreSQL + OTel + Prometheus + Tempo + Grafana), and deploys serverlessly to GCP Always Free Cloud Run (~€0/month default) via Terraform and keyless GitHub Actions OIDC.

## 1. Local FastAPI Runner & SSE API

Install API dependencies and launch the local server (binds to loopback `127.0.0.1:8731` by default):

```sh
python -m pip install -r requirements/api.txt
faultline serve
# or: python -m faultline.serving.server
```

Open `http://127.0.0.1:8731/#runner`. **Replay** mode uses stored SQL proposals and executes real `dbt` builds in a temporary project. For **live inference**, install [`requirements/model.txt`](../requirements/model.txt) and cache the pinned model weights via `python -m faultline.evaluation.taxi_lab.fetch --model` before starting the server. The recorded sample [`examples/live-trace.json`](../examples/live-trace.json) captures one complete `99.6 s` live GPU run on an RTX 4070 Laptop GPU.

### HTTP Endpoints

| Method & Path | Description |
| --- | --- |
| `POST /api/runs` | Starts a single-concurrency run across bundled scenarios (`checkout`, `checkout_fanout`, `late_arrivals`, `incremental_backfill`, `refund_leakage`, `healthy_checkout`, `broken_source`). Requires JSON `{"mode":"replay"\|"live","scenario":"checkout"}` and CSRF header `X-Faultline: local`. |
| `GET /api/runs` | Returns the last 50 runs, runtime capabilities, scenario catalog, and aggregate token/latency telemetry. |
| `GET /api/runs/{id}` | Returns execution step events and the final verification report. |
| `GET /api/runs/{id}/stream` | Server-Sent Events (SSE) live step stream for in-flight runs. |
| `GET /api/runs/{id}/trace` | Exports the run as a canonical OpenTelemetry OTLP JSON trace (`resourceSpans`). |
| `GET /api/runs/{id}/patch` | Serves the verified Git review patch only when all dbt + holdout gates passed. |
| `GET /api/rca/demo` | Returns multi-layer DAG RCA demo output. |
| `GET /metrics` | Prometheus metrics endpoint. |
| `GET /healthz` | Liveness and Cloud Run startup probe. |

**Security controls**: rejects wildcard values in `FAULTLINE_HTTPS_HOSTS` and `FAULTLINE_TRUSTED_HOSTS`, enforces exact Host matching, blocks cross-origin and HTTP-downgrade `POST` requests, requires `X-Faultline`, and rejects unknown JSON fields (`422`). Keep a single process per SQLite database (`runs/history.sqlite3`); restarting marks unfinished jobs as `interrupted`.

### Persistence & Integration Tests

To persist history in PostgreSQL instead of SQLite, set `FAULTLINE_DATABASE_URL` to a SQLAlchemy `postgresql+psycopg` URL or launch the bundled Compose stack:

```sh
docker compose up --build
```

Run the API integration test suite against SQLite (CI also executes it against an ephemeral PostgreSQL 16 database):

```sh
python tests/check_api.py
```

---

## 2. Full Observability Stack (OTel + Prometheus + Tempo + Grafana)

Launch the API alongside PostgreSQL 16, OpenTelemetry Collector, Prometheus (`5s` scrape), Grafana Tempo, and Grafana (`uid: faultline-overview`; configs live under [`observability/`](../observability/)):

```sh
docker compose -f docker-compose.yml -f docker-compose.observability.yml up --build
python tests/verify_observability_stack.py --timeout 120
```

When `OTEL_EXPORTER_OTLP_ENDPOINT` is configured, [`src/faultline/serving/otel_exporter.py`](../src/faultline/serving/otel_exporter.py) emits live OTLP/HTTP JSON traces (`POST /api/runs` server span → `faultline.run.<scenario>` → LangGraph step spans, with proto3 string `intValue` typing) and metrics (`faultline.otlp.runs`, `tokens.in`, `tokens.out`, `duration_ms`). Set `FAULTLINE_TRUSTED_HOSTS` to allow exact container-network hostnames for Prometheus scraping.

---

## 3. Cloud Deployment: GCP Always Free Cloud Run & OIDC

[`infra/terraform/`](../infra/terraform/) provisions a scale-to-zero Cloud Run v2 demo designed to stay within GCP free allowances (**~€0/month** for light traffic):

- **Cloud Run v2** (`europe-west1`, `min=0`, `max=1`, `1 vCPU / 1 GiB`, `/healthz` startup probe, ephemeral `/tmp/faultline/history.sqlite3`).
- **Artifact Registry** with a 1-image retention cleanup policy (within the 0.5 GiB free tier).
- **Keyless GitHub Actions OIDC** (Workload Identity Federation scoped strictly to `owner/repo`—zero static JSON service-account keys) plus optional €1 monthly budget alerts.
- **Automated manual-dispatch CD workflow** ([`.github/workflows/deploy-cloudrun.yml`](../.github/workflows/deploy-cloudrun.yml)): builds from `git archive HEAD`, pushes via OIDC, sets exact `FAULTLINE_HTTPS_HOSTS`, deploys Cloud Run, and smoke-tests `/healthz`, `/api/rca/demo`, and `/metrics`.
- **Opt-in persistent PostgreSQL 16** (paid): enable via `-var="enable_cloud_sql=true"` with `allow_public_access = false` (provisions Cloud SQL `db-f1-micro` + Secret Manager password).

Full bootstrap instructions, variable tables, and custom hostname setup live in [`infra/terraform/README.md`](../infra/terraform/README.md).

### BigQuery Always Free SQL Adapter

[`src/faultline/backends/bigquery.py`](../src/faultline/backends/bigquery.py) transpiles DuckDB SQL to BigQuery SQL (`168/168` queries across `train`, `test`, and `eval_v2` verified cleanly) and wraps query dry-runs in `dry_run_cost_guard()` with strict `max_bytes_billed` enforcement.

---

## 4. MCP Stdio Client Setup

Install the MCP extra and verify the read-only review server end-to-end:

```sh
python -m pip install -r requirements/mcp.txt
python tests/check_mcp.py
```

To register either MCP server in a local MCP client (Claude Desktop, Cursor, etc.), point the command at your virtual environment's `faultline` binary (or `python -m faultline.serving.review_server` / `python -m faultline.agents.tools`):

```json
{
  "mcpServers": {
    "faultline-review": {
      "command": "/path/to/.venv/bin/faultline",
      "args": ["mcp", "--server", "review"]
    },
    "faultline-active": {
      "command": "/path/to/.venv/bin/faultline",
      "args": ["mcp", "--server", "active"]
    }
  }
}
```

---

## 5. Offline Web Explorer Development

The GitHub Pages explorer is a single self-contained HTML artifact ([`index.html`](../index.html)) bundling recorded runs, the checkout incident, enterprise loop data, and [Geist fonts](https://github.com/vercel/geist-font) with their licenses.

1. Edit [`web/viewer.html`](../web/viewer.html) and source files under [`web/ui/`](../web/ui/).
2. Rebuild [`index.html`](../index.html) via:
   ```sh
   python web/render.py
   ```
3. Run headless Chromium Playwright checks across desktop and mobile viewports (`320 px` to `1366 px`, keyboard navigation `J`/`K`/`/`, deep links, and strategy diffs):
   ```sh
   python -m pip install playwright
   python -m playwright install chromium
   python tests/check_viewer.py
   ```
