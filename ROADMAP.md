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

## Block 3 · Planned — live observability and distributed validation

- Emit live OTLP traces from FastAPI to the OpenTelemetry Collector. Follow a repair from the API request through diagnosis, tool calls and verification.
- Verify the live Docker Compose stack end to end. Capture Tempo trace and Grafana dashboard screenshots from the same run.
- Optionally add a PySpark distributed validation backend for the UNIR MVABD TFM. Compare its results against DuckDB on identical fixtures before measuring scale.
