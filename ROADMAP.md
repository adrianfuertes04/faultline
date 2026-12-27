# Faultline roadmap

## Completed milestones

| Milestone | Evidence and scope |
| --- | --- |
| Multi-model scaling | Compared local Qwen2.5-Coder 0.5B, 1.5B and 3B on the same dbt scenarios. See the [recorded runs](examples/scaling.json). |
| Phase A · Benchmark | Built [64 scenarios](benchmark_suite.py) with 44 training and 20 test cases, disjoint domains, holdout data and controls for unnecessary edits. |
| Phase B · Diagnosis | Added [ML anomaly detection](anomaly.py), [multi-layer RCA](rca.py) with 5/5 fixture diagnoses correct, and [five active MCP tools](agent_tools.py) for investigation and verification. |
| Phase C · RLVR | Trained the `Faultline-Coder-1.5B` LoRA adapter with verified SFT and preference data. The [held-out run](examples/rlvr-test-ft-1.5b.json) solved 2/14 repairs and made 0/6 false edits on controls. |
| Phase D · Review and observability | Added OTel trace export, Prometheus metrics, [Collector, Tempo and Grafana configuration](docker-compose.observability.yml), the [PR bot](pr_bot.py), and the DAG, Pareto and live SSE views in the UI. |

## Block 1 · Completed

- **16-model production-scale dbt warehouse** ([enterprise_warehouse/](enterprise_warehouse/), [warehouse_scale.py](warehouse_scale.py), [test_enterprise_warehouse.py](test_enterprise_warehouse.py)): 5 staging + 5 intermediate + 6 mart models, 3 macros, 2 `is_incremental()` models, 66 schema tests and 7 singular reconciliation tests. Verified at **100,000 orders (637,734 raw rows in 0.43 s, 89/89 dbt passed)** and **1,000,000 orders (6,379,691 raw rows in 3.40 s, 89/89 dbt passed)**, plus unseen holdout, consecutive incremental idempotency, and all 5 injected multi-layer faults.
- **Multi-turn ReAct tool-calling agent** ([react_agent.py](react_agent.py), [test_react_agent.py](test_react_agent.py)): LangGraph ReAct agent selecting among 7 tools (`get_dag_lineage`, `query_duckdb_sample`, `profile_join_cardinality`, `inspect_git_history`, `read_model_sql`, `run_dbt_sandbox`, `submit_decision`) with strict JSON parsing, duplicate-call guard, step budget, mandatory sandbox verification guard before review submission, OTLP traces, and `compare_fixed_vs_react()` ablation helper (15/15 tests passed in full dbt env).
- **Installable `src/faultline/` package, CLI & real Git worktree pipeline** ([pyproject.toml](pyproject.toml), [src/faultline/](src/faultline/), [test_cli_worktree.py](test_cli_worktree.py)): unified `faultline` CLI (`diagnose`, `repair`, `eval`, `serve`, `mcp`), isolated `GitWorktreeSandbox` verifying patches on committed `HEAD` with zero caller-tree mutation and zero leftover branches on healthy/blocked/dry runs (10/10 tests passed in full dbt env; wheel & sdist built and installed cleanly).

### Try the command line

Use Python 3.12 or newer and install with `python -m pip install -e ".[dbt,mcp]"`. Run `faultline --help` for all commands. For a trusted Git repository containing a self-contained dbt project and local DuckDB profile, run

```sh
faultline diagnose /path/to/repo --dbt-subdir analytics
faultline repair /path/to/repo --dbt-subdir analytics --sql-file candidate.sql
faultline eval --summary
```

Diagnosis reads committed `HEAD`. Local edits and untracked inputs are excluded. The default repair discards the temporary checkout and branch. Use `--keep-branch` for a local review commit. Without a SQL file, a repair requires the model extra and cached weights. Add `--engine react` to use the tool-calling agent.

`--open-pr` previews the request in a dry run. Combining it with `--commit --repo-slug owner/repo` pushes a verified branch and opens a GitHub PR. Live publication needs Git push credentials and `GITHUB_TOKEN`.

## Block 2 · Planned — RLVR v2

1. Diagnose the 12 missed test-split repairs. Separate failure analysis from training and retain an independent evaluation set for future iterations.
2. Collect multi-temperature samples and compare GRPO with the current LoRA baseline. Evaluate 4-bit QLoRA on Qwen2.5-Coder-3B and 7B on an RTX 4070, recording peak memory and runtime.
3. Target higher Pass@k than the corresponding base model at **0.0% false edits** on controls. Match the attempt budgets and report counts, paired bootstrap confidence intervals and an exact McNemar test for paired outcomes.
4. Measure a frontier model ceiling under the same evidence, tool limits and verification criteria.

## Block 3 · Completed — live observability and distributed validation

- **Live OTLP/HTTP JSON trace and metric export** ([otel_exporter.py](otel_exporter.py), [server.py](server.py), [test_otel_exporter.py](test_otel_exporter.py)): FastAPI emits canonical OTLP/HTTP JSON traces (`POST /api/runs` server span -> `faultline.run.<scenario>` -> LangGraph step spans, string `intValue` proto3 typing) and metrics (`faultline.otlp.runs`, `tokens.in`, `tokens.out`, `duration_ms`) when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured, and supports exact `FAULTLINE_TRUSTED_HOSTS` for Prometheus container scraping.
- **Live Docker Compose E2E verifier & CI job** ([verify_observability_stack.py](verify_observability_stack.py), [docker-compose.observability.yml](docker-compose.observability.yml), [test.yml](.github/workflows/test.yml)): `observability-e2e` brings up API + PostgreSQL 16 + OTel Collector + Prometheus (`5s` scrape) + Tempo + Grafana (`uid: faultline-overview`), executes real replay runs, and asserts Prometheus metrics, live Tempo trace ingestion, and provisioned Grafana datasources/dashboards.
- **PySpark distributed validation backend** ([spark_backend.py](spark_backend.py), [test_spark_backend.py](test_spark_backend.py), [requirements-spark.txt](requirements-spark.txt)): SQLGlot DuckDB → Spark SQL transpiler (including `QUALIFY` rewrites; 128/128 benchmark queries transpiled cleanly), Spark DataFrame source checks + multiset parity verifier, and `pyspark-parity` CI job running Temurin Java 17 + Apache Spark for parity and 20K-row Parquet scale benchmarks.
