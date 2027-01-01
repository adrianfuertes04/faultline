# Faultline System Architecture

Faultline separates **deterministic diagnosis and verification** from **LLM SQL synthesis**. Local coding models never touch live warehouses, never bypass SQL allowlists, and never run on healthy models or corrupted upstream sources.

![Faultline end-to-end architecture](figures/fig4-system-architecture.svg)

## End-to-End Decision Loop

The LangGraph workflow runs identical verification gates for both recorded replay runs and live local GPU inference:

```mermaid
flowchart LR
    D[Run dbt] -->|healthy| N[No change · 0 LLM calls]
    D -->|source PK/FK failure| B[Block upstream · 0 LLM calls]
    D -->|model test failure| P[Propose SQL]
    P --> V[SQLGlot AST Allowlist]
    V --> T[Rebuild & test in Worktree]
    T -->|retry budget left| P
    T -->|pass| H[Unseen Holdout + Fuzzer]
    H -->|pass| A[FinOps + Contract PR for Review]
```

A healthy model exits at `no_change` before loading model weights; an upstream source primary-key or referential integrity violation routes directly to `blocked` (`block_upstream`) with zero SQL edits; any AST rejection, exhausted retry budget, or holdout failure stops without writing a patch.

## 1. Anomaly Detection & Multi-Layer DAG RCA

- **Statistical & ML anomaly ensemble** ([`src/faultline/analysis/anomaly.py`](../src/faultline/analysis/anomaly.py)): combines a strictly leakage-free rolling EWMA control chart ($\alpha = 0.3$), Modified Z-Score (MAD, threshold `3.0`), and `IsolationForest` (with a deterministic pure-Python fallback) plus weekly same-weekday seasonal residual scoring (`seasonal_period=7`). `scan_duckdb_metrics()` scans DuckDB warehouse metric tables directly.
- **Continuous micro-batch drift monitor** ([`src/faultline/analysis/drift_monitor.py`](../src/faultline/analysis/drift_monitor.py)): monitors daily DuckDB KPI batches prefix-only, applies weekend-aware median imputation on quarantined days so incidents do not poison future baselines, and triggers automated RCA and worktree repair when an anomaly fires.
- **Topological multi-layer DAG RCA** ([`src/faultline/analysis/rca.py`](../src/faultline/analysis/rca.py), [`src/faultline/analysis/enterprise_rca.py`](../src/faultline/analysis/enterprise_rca.py)):
  1. Parses dbt `manifest.json` and `run_results.json`.
  2. Traces upstream column lineage with SQLGlot.
  3. Probes read-only DuckDB layer invariants topologically from `raw` → `staging` → `intermediate` → `mart`.
  4. Inspects recent Git history for modified culprit models.
  5. Outputs a structured localization decision (`repair`, `block_upstream`, or `no_change`) with zero LLM calls.

## 2. Agent Orchestration: Fixed RCA vs. Multi-Turn ReAct

Faultline implements two LangGraph repair engines over the same dbt/DuckDB tooling:

- **Fixed deterministic RCA engine** (`--engine fixed`, [`src/faultline/agents/tools.py`](../src/faultline/agents/tools.py), [`src/faultline/repair/scenarios.py`](../src/faultline/repair/scenarios.py)): deterministically executes lineage localization, SQLGlot AST diagnostics, and DuckDB join-cardinality profiling before issuing a single focused SQL rewrite prompt (with bounded retry on initial dbt failure). Healthy and corrupted-source controls short-circuit before calling the LLM.
- **Multi-turn ReAct tool-calling agent** (`--engine react`, [`src/faultline/agents/react.py`](../src/faultline/agents/react.py)): a LangGraph agent choosing among 7 tools (`get_dag_lineage`, `query_duckdb_sample`, `profile_join_cardinality`, `inspect_git_history`, `read_model_sql`, `run_dbt_sandbox`, `submit_decision`) with:
  - Strict JSON action schema parsing (rejecting unknown tools, extra envelope keys, duplicate keys, and non-JSON `NaN`).
  - Duplicate-call guard and hard step budget.
  - Mandatory sandbox verification guard preventing `submit_decision(status="review")` unless `run_dbt_sandbox` succeeded.
  - OTLP span export and head-to-head comparison via [`src/faultline/agents/ablation.py`](../src/faultline/agents/ablation.py).

## 3. Isolated Git Worktree Pipeline & CLI

The installable package ([`pyproject.toml`](../pyproject.toml), [`src/faultline/`](../src/faultline/)) exposes a unified `faultline` CLI across 14 subcommands (`cli.py`, `pipeline.py`, `worktree.py`, `models.py`, `paths.py`):

- **Read-from-HEAD diagnosis**: `faultline diagnose` inspects committed `HEAD` so uncommitted local edits and untracked files never contaminate localization.
- **`GitWorktreeSandbox`** ([`src/faultline/worktree.py`](../src/faultline/worktree.py)): creates a disposable Git worktree checkout, validates every edit path against directory traversal, symlinks/junctions, and non-SQL extensions (`.yml`, `.py`, workflows, `profiles.yml` are all rejected), runs full `dbt build` + unseen holdout verification, and cleans up temporary worktrees/branches automatically on `no_change`, `blocked`, or `--dry-run`.
- **Single-model & compound multi-layer repair** ([`src/faultline/repair/enterprise.py`](../src/faultline/repair/enterprise.py), [`src/faultline/repair/compound.py`](../src/faultline/repair/compound.py)): supports repairing single faults as well as two simultaneous cross-layer faults iteratively inside one `GitWorktreeSandbox` and one unified multi-file PR diff.
- **Pinned local model registry** ([`src/faultline/models.py`](../src/faultline/models.py)): pins exact Hugging Face commit revisions for `qwen-0.5b`, `qwen-1.5b`, `qwen-3b`, and `qwen-7b`, plus optional PEFT LoRA / 4-bit NF4 QLoRA adapters.

## 4. Safety, Blast Radius FinOps, Contract Synthesis & PR Bot

- **SQLGlot SELECT allowlist & DuckDB sandbox**: rejects DDL/DML, stacked statements, `COPY`, `ATTACH`, `PRAGMA`, `read_csv_auto`, `read_parquet`, `duckdb_secrets()`, `duckdb_tables()`, `glob`, `getenv`, `current_setting`, recursive CTEs, CTE table shadowing, SQL comments, and Jinja injection; executes in-memory with `enable_external_access = false`.
- **Property-based adversarial holdout fuzzer** ([`src/faultline/evaluation/fuzzer.py`](../src/faultline/evaluation/fuzzer.py)): synthesizes 5 adversarial edge-case fixtures from public table schemas and ASTs (`unmatched_left_join`, `zero_denominator`, `null_propagation`, `retry_duplicates`, `utc_boundary_shift`) to catch reward-hacking patches that slip past static holdouts.
- **Blast radius & Data FinOps analyzer** ([`src/faultline/analysis/blast_radius.py`](../src/faultline/analysis/blast_radius.py)): computes symmetric multiset row diffs and KPI deltas across all 16 warehouse models, verifies `0` lateral regressions outside the transitive `culprit+` DAG slice, and estimates targeted vs. full-warehouse backfill scan bytes and BigQuery on-demand cost (`$6.25/TB` analytical proxy).
- **Mutation-verified dbt contract synthesis** ([`src/faultline/repair/contracts.py`](../src/faultline/repair/contracts.py)): analyzes the before/after SQLGlot AST diff to synthesize read-only dbt singular regression tests (`join_removed_grain_preserved`, `predicate_restored`, `expression_changed`, `aggregation_changed`) and accepts a contract only if it fails on the broken Month-1 model (`failures > 0`), passes on the repaired Month-1 model (`0`), and passes on the unseen Month-2 holdout (`0`).
- **GitHub PR Bot** ([`src/faultline/agents/pr_bot.py`](../src/faultline/agents/pr_bot.py), [`.github/workflows/faultline-pr.yml`](../.github/workflows/faultline-pr.yml)): formats review-ready PR bodies with color-coded Mermaid lineage DAGs, before/after dbt check tables, unified SQL diffs, blast-radius/contract evidence, and token/latency telemetry—or upstream-blocked incident alerts when `block_upstream` fires.

## 5. MCP Servers (Active & Read-Only Review)

Faultline ships two Model Context Protocol (MCP) servers over stdio (`faultline mcp --server active|review`):

1. **Active investigation & verification server** ([`src/faultline/agents/tools.py`](../src/faultline/agents/tools.py)): exposes 5 live tools over stdio—`get_dag_lineage`, `query_duckdb_sample` (guarded against file/catalog exfiltration), `inspect_git_history`, `profile_join_cardinality`, and `run_dbt_sandbox`.
2. **Read-only evidence review server** ([`src/faultline/serving/review_server.py`](../src/faultline/serving/review_server.py)): reads bundled JSON reports and synthetic CSVs without executing user SQL, invoking models, or mutating files.

| Review MCP Tool | Purpose |
| --- | --- |
| `compare_strategies` | Compare outcomes, attempt counts, and output tokens for the 12 NYC Taxi cases. |
| `inspect_case` | Retrieve the SQL and month-by-month test feedback for one NYC Taxi case. |
| `trace_duplicate_bookings` | Recompute the checkout overstatement by order from the original seed files. |
| `inspect_checkout` | Inspect a guided checkout stage and retrieve the review patch at holdout. |
| `suite_scorecard` | Compare baseline vs. AST+cardinality scorecards, false edits, and token use across dbt scenarios. |
| `inspect_scenario` | Inspect one recorded dbt scenario run, AST findings, holdout checks, and telemetry. |
| `scaling_benchmark` | Compare verified repairs, holdout catches, decoding time, and reference API $/repair across models. |

## 6. Observability & Distributed SQL Backends

- **Telemetry & Observability** ([`src/faultline/serving/server.py`](../src/faultline/serving/server.py), [`src/faultline/serving/otel_exporter.py`](../src/faultline/serving/otel_exporter.py), [`observability/`](../observability/)): exports Prometheus `/metrics`, live SSE step streaming (`/api/runs/{id}/stream`), OTLP JSON trace downloads (`/api/runs/{id}/trace`), and live OTLP/HTTP JSON trace & metric push to an OTel Collector, Tempo, and provisioned Grafana dashboards (`uid: faultline-overview`).
- **PySpark distributed validation backend** ([`src/faultline/backends/spark.py`](../src/faultline/backends/spark.py), [`requirements/spark.txt`](../requirements/spark.txt)): transpiles DuckDB SQL to Spark SQL via SQLGlot (including `QUALIFY` rewrites; `128/128` queries across the 64 benchmark scenarios transpile cleanly), checks DuckDB ↔ PySpark verdict parity, and benchmarks Parquet scale in the `pyspark-parity` CI job (Temurin Java 17 + PySpark).
- **BigQuery Always Free SQL adapter** ([`src/faultline/backends/bigquery.py`](../src/faultline/backends/bigquery.py)): transpiles DuckDB SQL to BigQuery SQL (`168/168` queries across `train`, `test`, and `eval_v2` verified cleanly) and includes `dry_run_cost_guard()` with strict `max_bytes_billed` enforcement.

## 7. Bundled Warehouse Fixtures

- **16-model Enterprise dbt Warehouse** ([`enterprise_warehouse/`](../enterprise_warehouse/), [`src/faultline/evaluation/warehouse_scale.py`](../src/faultline/evaluation/warehouse_scale.py)): 5 staging (`stg_*`), 5 intermediate (`int_*`), and 6 mart (`mart_*`) models, 3 macros, 2 `is_incremental()` models, 66 schema tests, and 7 singular reconciliation tests (`73` tests = `89` build nodes). Scales deterministically to **100K orders (`637,734` raw rows in `0.43 s`, `89/89` dbt passed)** and **1M orders (`6,379,691` raw rows in `3.40 s`, `89/89` dbt passed)** with unseen Month-2 holdout data and 5 injectable multi-layer faults.
- **Guided Checkout Incident Warehouse** ([`warehouse/`](../warehouse/), [`src/faultline/repair/incident.py`](../src/faultline/repair/incident.py)): standalone synthetic dbt fixture where split payments inflate `booked_cents` by 40% while `paid_cents` passes reconciliation, verified against a holdout dataset containing a zero-payment channel.
