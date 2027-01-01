# Faultline roadmap

## Completed milestones

| Milestone | Evidence and scope |
| --- | --- |
| Multi-model scaling | Compared local Qwen2.5-Coder 0.5B, 1.5B and 3B on the same dbt scenarios. See the [recorded runs](../examples/scaling.json). |
| Phase A · Benchmark | Built [64 scenarios](../src/faultline/evaluation/benchmark_suite.py) with 44 training and 20 test cases, disjoint domains, holdout data and controls for unnecessary edits. |
| Phase B · Diagnosis | Added [ML anomaly detection](../src/faultline/analysis/anomaly.py), [multi-layer RCA](../src/faultline/analysis/rca.py) with 5/5 fixture diagnoses correct, and [five active MCP tools](../src/faultline/agents/tools.py) for investigation and verification. |
| Phase C · RLVR | Trained the `Faultline-Coder-1.5B` LoRA adapter with verified SFT and preference data. The [held-out run](../examples/rlvr-test-ft-1.5b.json) solved 2/14 repairs and made 0/6 false edits on controls. |
| Phase D · Review and observability | Added OTel trace export, Prometheus metrics, [Collector, Tempo and Grafana configuration](../docker-compose.observability.yml), the [PR bot](../src/faultline/agents/pr_bot.py), and the DAG, Pareto and live SSE views in the UI. |

## Block 1 · Completed

- **16-model production-scale dbt warehouse** ([enterprise_warehouse/](../enterprise_warehouse/), [warehouse_scale.py](../src/faultline/evaluation/warehouse_scale.py), [test_enterprise_warehouse.py](../tests/test_enterprise_warehouse.py)): 5 staging + 5 intermediate + 6 mart models, 3 macros, 2 `is_incremental()` models, 66 schema tests and 7 singular reconciliation tests. Verified at **100,000 orders (637,734 raw rows in 0.43 s, 89/89 dbt passed)** and **1,000,000 orders (6,379,691 raw rows in 3.40 s, 89/89 dbt passed)**, plus unseen holdout, consecutive incremental idempotency, and all 5 injected multi-layer faults.
- **Multi-turn ReAct tool-calling agent** ([react.py](../src/faultline/agents/react.py), [test_react_agent.py](../tests/test_react_agent.py)): LangGraph ReAct agent selecting among 7 tools (`get_dag_lineage`, `query_duckdb_sample`, `profile_join_cardinality`, `inspect_git_history`, `read_model_sql`, `run_dbt_sandbox`, `submit_decision`) with strict JSON parsing, duplicate-call guard, step budget, mandatory sandbox verification guard before review submission, OTLP traces, and `compare_fixed_vs_react()` ablation helper (15/15 tests passed in full dbt env).
- **Installable `src/faultline/` package, CLI & real Git worktree pipeline** ([pyproject.toml](../pyproject.toml), [src/faultline/](../src/faultline/), [test_cli_worktree.py](../tests/test_cli_worktree.py)): unified `faultline` CLI (`diagnose`, `repair`, `eval`, `serve`, `mcp`, `security`, `drift`, `figures`, `enterprise-repair`, `monitor`, `fuzz`, `blast-radius`, `synthesize-tests`, `compound-repair`), isolated `GitWorktreeSandbox` verifying patches on committed `HEAD` with zero caller-tree mutation and zero leftover branches on healthy/blocked/dry runs (10/10 tests passed in full dbt env; wheel & sdist built and installed cleanly).

### Try the command line

Use Python 3.12 or newer and install with `python -m pip install -e ".[dbt,mcp]"`. Run `faultline --help` for all commands. For a trusted Git repository containing a self-contained dbt project and local DuckDB profile, run

```sh
faultline diagnose /path/to/repo --dbt-subdir analytics
faultline repair /path/to/repo --dbt-subdir analytics --sql-file candidate.sql
faultline eval --summary
```

Diagnosis reads committed `HEAD`. Local edits and untracked inputs are excluded. The default repair discards the temporary checkout and branch. Use `--keep-branch` for a local review commit. Without a SQL file, a repair requires the model extra and cached weights. Add `--engine react` to use the tool-calling agent.

`--open-pr` previews the request in a dry run. Combining it with `--commit --repo-slug owner/repo` pushes a verified branch and opens a GitHub PR. Live publication needs Git push credentials and `GITHUB_TOKEN`.

## Block 2 · Completed — RLVR v2 (GRPO, 4-bit QLoRA & statistical rigor)

- **Forensic failure diagnosis & independent post-diagnosis evaluation split (`eval_v2`)** ([eval_v2.py](../src/faultline/evaluation/eval_v2.py), [stats.py](../src/faultline/evaluation/stats.py), [test_eval_v2_stats.py](../tests/test_eval_v2_stats.py)):
  - Diagnosed the 12 missed `test`-split repairs of RLVR v1 (`Faultline-Coder-1.5B`): 9 / 12 were EOS / trailing-syntax degeneration caused by unnormalized-sum DPO (`reduction="sum"`) after 3 epochs of batch-size-1 SFT, while `Base 3B` missed 10 / 14 via over-escalation plus 2 / 6 false edits on controls.
  - Added a completely fresh 20-scenario `eval_v2` split across 5 brand-new domains (`insurance_policies`, `retail_inventory`, `edtech_courses`, `freight_customs`, `cloud_metering`) with zero overlap in domains, model names, or base/holdout tables against both `train` and `test` (verified programmatically by `verify_zero_leakage()` and 17 / 17 tests).
- **Online GRPO + length-normalized DPO v2 + 4-bit NF4 QLoRA on RTX 4070 8 GB** ([rlvr.py](../src/faultline/training/rlvr.py), [runner.py](../src/faultline/evaluation/runner.py), [models.py](../src/faultline/models.py), [test_rlvr.py](../tests/test_rlvr.py), [examples/rlvr-v2-summary.json](../examples/rlvr-v2-summary.json)):
  - Trained strictly on the 44-scenario `train` split (never touching `test` or `eval_v2`).
  - **Length-normalized DPO v2 + SFT anchor (`1.5B`)**: eliminated 100% of EOS/trailing-syntax failures (`9 → 0` on `test`, `6 → 0` on `eval_v2`), jumping to **11 / 14 (78.6%)** on `test` and **10 / 14 (71.4%)** on `eval_v2` (`3,738 MB` peak VRAM, `241 s`).
  - **Online GRPO + Schulman $k_3$ KL (`1.5B` bf16 LoRA)**: reached **12 / 14 (85.7%)** with **0 / 6 (0.0%) false edits** and `+0.850` mean reward on `test` (exact McNemar **$p = 0.00098$** vs Base `1.5B`, **$p = 0.00195$** vs RLVR v1), and **12 / 14 (85.7%)** on unseen `eval_v2` (exact McNemar **$p = 0.00049$**; `3,471 MB` peak VRAM, `711 s`).
  - **4-bit NF4 QLoRA + Online GRPO (`3B`)**: fitted cleanly in **3,370 MB peak VRAM** (less than `1.5B` bf16 LoRA; `1,235 s` on RTX 4070) and achieved **12 / 14 (85.7%)** with **0 / 6 (0.0%) false edits** on `test` (vs Base `3B` 4 / 14: `+57.1 pp`, 95% bootstrap CI `[+28.6%, +85.7%]`, exact McNemar **$p = 0.00781$**; all-scenario exact McNemar **$p = 0.00195$**) and **13 / 14 (92.9%)** with **0 / 6 (0.0%) false edits** and **`+0.960` mean reward** on unseen `eval_v2` (vs Base `3B` 2 / 14: `+78.6 pp`, 95% bootstrap CI `[+57.1%, +100.0%]`, exact McNemar **$p = 0.00098$**; all-scenario exact McNemar **$p = 0.00024$**).
- **Pinned 7B checkpoint & frontier ceiling runner**: added pinned `qwen-7b` (`Qwen/Qwen2.5-Coder-7B-Instruct`) and `--openai-model` / `--base-url` support in [runner.py](../src/faultline/evaluation/runner.py) under the exact same frozen prompt, attempt budget and DuckDB holdout verifier (live remote/7B runs require API credentials or fetching the 15 GB checkpoint).

## Future work

- **Modern 2025/2026 model ceiling comparison**: evaluate a current-generation local small model (e.g., 4-bit `Qwen3-4B` / `Qwen3-8B` on RTX 4070) and/or a frontier API model via `python -m faultline.evaluation.runner --openai-model` under the exact same frozen prompt, attempt budget, and DuckDB holdout verifier across `test` and `eval_v2` to benchmark `Faultline-Coder-3B` against newer zero-shot baselines.
- **Live Cloud Run Always Free demo & Hugging Face release**: deploy the serverless Cloud Run stack ([infra/terraform/](../infra/terraform/) + [deploy-cloudrun.yml](../.github/workflows/deploy-cloudrun.yml), ~0 EUR/mo, optionally exposing [server.py](../src/faultline/serving/server.py) in lightweight `replay` + RCA + SSE mode on `*.cloud.run`) and publish the verified `Faultline-Coder-3B-QLoRA-GRPO` adapter via `python -m faultline.training.publish_hf --push`.

## Block 3 · Completed — live observability and distributed validation

- **Live OTLP/HTTP JSON trace and metric export** ([otel_exporter.py](../src/faultline/serving/otel_exporter.py), [server.py](../src/faultline/serving/server.py), [test_otel_exporter.py](../tests/test_otel_exporter.py)): FastAPI emits canonical OTLP/HTTP JSON traces (`POST /api/runs` server span -> `faultline.run.<scenario>` -> LangGraph step spans, string `intValue` proto3 typing) and metrics (`faultline.otlp.runs`, `tokens.in`, `tokens.out`, `duration_ms`) when `OTEL_EXPORTER_OTLP_ENDPOINT` is configured, and supports exact `FAULTLINE_TRUSTED_HOSTS` for Prometheus container scraping.
- **Live Docker Compose E2E verifier & CI job** ([verify_observability_stack.py](../tests/verify_observability_stack.py), [docker-compose.observability.yml](../docker-compose.observability.yml), [test.yml](../.github/workflows/test.yml)): `observability-e2e` brings up API + PostgreSQL 16 + OTel Collector + Prometheus (`5s` scrape) + Tempo + Grafana (`uid: faultline-overview`), executes real replay runs, and asserts Prometheus metrics, live Tempo trace ingestion, and provisioned Grafana datasources/dashboards.
- **PySpark distributed validation backend** ([spark.py](../src/faultline/backends/spark.py), [test_spark_backend.py](../tests/test_spark_backend.py), [requirements/spark.txt](../requirements/spark.txt)): SQLGlot DuckDB → Spark SQL transpiler (including `QUALIFY` rewrites; 128/128 benchmark queries transpiled cleanly), Spark DataFrame source checks + multiset parity verifier, and `pyspark-parity` CI job running Temurin Java 17 + Apache Spark for parity and 20K-row Parquet scale benchmarks.
