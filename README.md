# Faultline

[![CI](https://github.com/adrianfuertes04/faultline/actions/workflows/test.yml/badge.svg)](https://github.com/adrianfuertes04/faultline/actions/workflows/test.yml)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)
![Stack](https://img.shields.io/badge/stack-DuckDB%20%C2%B7%20dbt%20%C2%B7%20LangGraph%20%C2%B7%20PySpark-222222)
[![Live Explorer](https://img.shields.io/badge/demo-Live%20Explorer-1f6feb)](https://adrianfuertes04.github.io/faultline/)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Autonomous anomaly detection, topological root-cause localization, worktree-verified SQL repair, and RLVR post-training for silent dbt/DuckDB metric bugs.

[SQL Benchmark](https://adrianfuertes04.github.io/faultline/) · [RLVR v2](https://adrianfuertes04.github.io/faultline/#suite/late_arrivals/diagnosed/training) · [DAG & RCA](https://adrianfuertes04.github.io/faultline/#rca) · [Enterprise Loop](https://adrianfuertes04.github.io/faultline/#rca/int_fanout/int_order_payments/enterprise) · [Agent Trace](https://adrianfuertes04.github.io/faultline/#runner)

![Faultline trace explorer](docs/assets/trace.png)

## Why Faultline?

- **Silent data corruption vs. crashing jobs**: SQL pipelines that exit `0` while inflating bookings by 40% (one-to-many join fanout), dropping late partitions, or miscomputing weighted ratios pass standard CI and corrupt downstream KPIs.
- **Zero-false-edit safety contract**: Deterministic upstream checks and topological lineage short-circuit healthy models (`no_change`) and corrupted raw sources (`block_upstream`) with `0` LLM calls and `0` false edits.
- **Triple-gate isolated verification**: Every candidate SQL edit runs inside a disposable [`GitWorktreeSandbox`](src/faultline/worktree.py) against a SQLGlot SELECT allowlist, full `dbt build` + unseen holdout fixtures, and property-based adversarial fuzzing before human PR review.

## Architecture

![Faultline system architecture](docs/figures/fig4-system-architecture.svg)

`Detect → Localize → Repair in Worktree → Verify (dbt + Holdout + Fuzzer) → FinOps & Contract PR → Human Review`

## Key Results

All figures below come directly from recorded artifacts in [`examples/`](examples/) and [`reports/`](reports/) (hardware: NVIDIA RTX 4070 Laptop GPU, 8 GB VRAM).

| Pillar | Evaluation Setup | Verified Result | Details |
| --- | --- | --- | --- |
| **RLVR v2 (`Faultline-Coder-3B`)** | 4-bit NF4 QLoRA + Online GRPO, unseen `eval_v2` | **13/14 (92.9%)**, **0/6** false edits, exact McNemar `p = 0.00098`, `3,370 MB` peak VRAM | [Training](docs/TRAINING.md) |
| **Fixed RCA vs. ReAct** | RTX 4070 live ablation, 5 multi-layer DAG faults | **4/5 vs. 0/5**, **12×** fewer tokens (`1,983` vs. `24,088`) | [Benchmarks](docs/BENCHMARKS.md#fixed-rca-vs-multi-turn-react-ablation) |
| **16-Model Enterprise RCA** | 5,000 orders (`31,950` rows), topological probes | **6/6 (100%)** localization (`0` LLM calls) | [Benchmarks](docs/BENCHMARKS.md#16-model-enterprise-warehouse-rca--repair) |
| **5.97M NYC TLC Drift** | 60 days real Yellow Taxi data, `seasonal_ensemble` (`period=7`) | **71.4%** recall (`5/7`), **5.0%** unmodified 60-day FPR | [Benchmarks](docs/BENCHMARKS.md#597m-row-nyc-tlc-temporal-drift-benchmark) |
| **Adversarial Holdout Fuzzer** | 5 synthesized edge-case classes, frozen benchmark | **46/46** refs OK (`0%` false rej.), **24/24 (100%)** mutants caught (incl. `reward_dates`) | [Benchmarks](docs/BENCHMARKS.md#property-based-adversarial-holdout-fuzzer) |
| **Red-Team Security** | 59 live vectors across 5 threat classes | **58/59 (98.3%)** blocked; SQL exfil/RCE **23/23 (100%)** | [Benchmarks](docs/BENCHMARKS.md#red-team-adversarial-security-scorecard) |
| **Blast Radius & FinOps** | 16 models, 4 SQL faults, BigQuery `$6.25/TB` proxy | **0** lateral regressions; **83.8%–99.99%** backfill scan savings | [Benchmarks](docs/BENCHMARKS.md#blast-radius--data-finops) |
| **Contract Synthesis** | AST-diff dbt singular tests, 3 real `dbt` gates | **4/4 (100%)** catch broken & pass primary + holdout | [Benchmarks](docs/BENCHMARKS.md#mutation-verified-dbt-contract-synthesis) |
| **Compound Repair** | `oracle_callback` harness, 2-fault worktrees | **4/4 (100%)** 2-fault multi-file PRs & upstream block | [Benchmarks](docs/BENCHMARKS.md#iterative-multi-layer-compound-repair) |
| **21-Day Drift Monitor** | Stateful micro-batch loop on RTX 4070 (`Faultline 3B`) | **2/2** true alerts, **0** false alerts (`Day 16` safe escalation, `Day 19` upstream block) | [Benchmarks](docs/BENCHMARKS.md#21-day-continuous-drift-monitor) |

![RLVR v2 Pass@k progression](docs/figures/fig1-rlvr-v2-progression.svg)

### Honest Limitations

- **Out-of-distribution 16-model enterprise repair gap**: On unseen multi-layer enterprise worktree repairs without diagnosed single-model prompts, `Qwen2.5-Coder 3B` Base verified `2/4` vs. `Faultline 3B` `1/4`—though `Faultline 3B` had `0` AST syntax errors vs. `2` semicolon rejections on Base, and both maintained `0` false edits.
- **Synthetic fixtures vs. production warehouses**: The 16-model warehouse (`5K`–`1M` orders) and `64 + 20` RLVR splits are deterministic DuckDB/dbt fixtures rather than live production warehouses with arbitrary dialects or custom macros.
- **Modern 2025/2026 baseline ceiling**: Head-to-head evaluation against newer zero-shot local models (`Qwen3`) and frontier APIs under the frozen prompt is tracked in [docs/ROADMAP.md](docs/ROADMAP.md).

<a id="reproduce"></a>
## Quickstart

Use Python 3.12+ in an activated virtual environment. No GPU or hosted API key is required for replay, RCA, fuzzing, or local API serving.

```sh
python -m pip install -e ".[dbt,mcp]"
faultline fuzz --offline
faultline serve
```

Launch the full FastAPI + PostgreSQL + OpenTelemetry + Prometheus + Tempo + Grafana observability stack in one command:

```sh
docker compose -f docker-compose.yml -f docker-compose.observability.yml up --build
```

Download the self-contained offline explorer ([`index.html`](index.html?raw=1)) to replay recorded traces in any browser, or invoke any of the **14 CLI subcommands** (`faultline --help`): `diagnose`, `repair`, `eval`, `serve`, `mcp`, `security`, `drift`, `figures`, `enterprise-repair`, `monitor`, `fuzz`, `blast-radius`, `synthesize-tests`, and `compound-repair`.

## Repository Structure

```text
faultline/
├── src/faultline/
│   ├── cli.py, pipeline.py, worktree.py, models.py, paths.py
│   ├── agents/          # Active MCP tools, ReAct agent, ablation, PR bot
│   ├── analysis/        # Anomaly ensemble, DAG RCA, drift monitor, blast radius
│   ├── repair/          # Incident, dbt suite, enterprise, compound, contracts
│   ├── evaluation/      # 64+20 RLVR benchmarks, stats, fuzzer, drift, security, taxi_lab/
│   ├── training/        # QLoRA + GRPO/DPO trainer, HF Hub safe publisher
│   ├── serving/         # FastAPI runner, read-only MCP review server, OTLP exporter
│   └── backends/        # PySpark parity & BigQuery cost-guarded SQL adapters
├── tests/               # Unit, integration, API, MCP, Playwright & observability tests
├── web/                 # Offline trace explorer templates, UI components & Geist fonts
├── requirements/        # Modular pinned lockfiles (base, dbt, api, mcp, model, train, spark)
├── docs/                # Deep-dive docs, roadmap, publication SVGs & assets
├── enterprise_warehouse/ & warehouse/   # 16-model & single-incident dbt projects
├── examples/ & reports/                 # Recorded benchmark JSON artifacts
├── infra/ & observability/              # GCP Cloud Run Terraform IaC & OTel/Grafana configs
└── huggingface/                         # Faultline-Coder-3B-QLoRA-GRPO model card
```

## Documentation

| Guide | Contents |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Multi-layer DAG RCA, Fixed vs. ReAct LangGraph agents, `GitWorktreeSandbox`, MCP servers, PR Bot, OTel & PySpark/BigQuery backends |
| [Benchmarks](docs/BENCHMARKS.md) | Complete scorecards, failure taxonomy, Pareto scaling, NYC TLC drift, 59-vector security scorecard, fuzzer, FinOps & compound repair |
| [RLVR v2 Training](docs/TRAINING.md) | Forensic v1 diagnosis, train-only split guarantee, length-normalized DPO, online GRPO + 4-bit NF4 QLoRA, McNemar/bootstrap statistics |
| [Deployment & Operations](docs/DEPLOYMENT.md) | FastAPI & SSE API, PostgreSQL, OTel/Prometheus/Tempo/Grafana stack, GCP Always Free Cloud Run IaC, MCP setup & viewer development |
| [Roadmap](docs/ROADMAP.md) | Completed engineering blocks (1–3) and upcoming modern-baseline & release milestones |
| [Model Card](huggingface/README.md) | `Faultline-Coder-3B-QLoRA-GRPO` weights card, inference snippet & safety scope |
| [Cloud Run IaC](infra/terraform/README.md) | ~€0/mo Always Free GCP Cloud Run bootstrap, keyless OIDC CD & opt-in Cloud SQL |

## License

Faultline's code is licensed under [Apache-2.0](LICENSE). Bundled Geist fonts under [`web/fonts/`](web/fonts/) retain their SIL OFL 1.1 licenses, and upstream Qwen2.5-Coder base weights retain their separate [Qwen Research License](https://huggingface.co/Qwen/Qwen2.5-Coder-3B-Instruct/blob/main/LICENSE).
