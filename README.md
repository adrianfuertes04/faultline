# Faultline

[SQL benchmark](https://adrianfuertes04.github.io/faultline/) · [Interactive dbt incident](https://adrianfuertes04.github.io/faultline/#checkout) · [dbt Eval Suite](https://adrianfuertes04.github.io/faultline/#suite) · [DAG & RCA](https://adrianfuertes04.github.io/faultline/#rca) · [Agent execution trace](https://adrianfuertes04.github.io/faultline/#runner) · [Test workflow](https://github.com/adrianfuertes04/faultline/actions/workflows/test.yml)

**Can a local coding model repair a metric that runs successfully but gives the wrong answer?**

I tested two repair strategies on 12 hand-written SQL bugs and 5,972,150 public New York taxi records. A small model solved seven cases on its first try. Feeding back failing test results alone recovered none. A second strategy that supplied a column catalog, a data profile and a fresh rewrite prompt recovered three more.

[Inspect the distance interval fix](https://adrianfuertes04.github.io/faultline/#benchmark/boundary/profile/2) or [download the offline explorer](index.html?raw=1). Compare the original SQL with the proposal side by side on desktop or in a single diff on mobile. Select A or B to compare strategies. Press J and K to move between cases or / to search. The explorer replays recorded runs. Python runs the model and the database.

Explore [model scaling](https://adrianfuertes04.github.io/faultline/#suite/late_arrivals/diagnosed/scaling), [post-training results](https://adrianfuertes04.github.io/faultline/#suite/late_arrivals/diagnosed/training) and the [enterprise repair loop](https://adrianfuertes04.github.io/faultline/#rca/int_fanout/int_order_payments/enterprise).

![Faultline trace explorer showing a verified fix for a half-open interval](trace.png)

## Run locally

Use Python 3.12 and an activated virtual environment. From the repository root, run

```sh
python -m pip install -r requirements-api.txt
python server.py
```

Open [the local runner](http://127.0.0.1:8731/#runner). **Replay** uses the stored SQL proposals and runs dbt again in a temporary project. For **live inference**, install the [model dependencies](requirements-model.txt) and run `python fetch.py --model` before starting the server. No hosted model or API key is required.

The **Agent runs** tab shows the execution timeline. Select a step to inspect generated SQL, dbt checks or the patch. During a local run the viewer refreshes once per second. The [public sample](examples/live-trace.json) captures one complete 99.6-second local inference run on an RTX 4070 Laptop GPU. Timestamps are offsets from launch. Step duration includes setup such as loading weights, while decoding time measures generation only. GitHub Pages serves the recording and never contacts a local backend.

The API binds to loopback (`127.0.0.1:8731`) by default. Keep it local, with a single process per database. It runs one job at a time across any bundled scenario (`checkout`, `checkout_fanout`, `late_arrivals`, `incremental_backfill`, `refund_leakage`, `healthy_checkout`, or `broken_source`). Restarting marks unfinished jobs as interrupted. The default history file is `runs/history.sqlite3`. To persist in PostgreSQL, set `FAULTLINE_DATABASE_URL` to a SQLAlchemy `postgresql+psycopg` URL or launch the bundled Compose stack:

```sh
docker compose up --build
```

- `POST /api/runs` starts a run with JSON `{"mode":"replay"|"live","scenario":"checkout"}` and header `X-Faultline: local`.
- `GET /api/runs` returns the last 50 runs, capabilities, scenario catalog and aggregate token/latency telemetry.
- `GET /api/runs/{id}` returns the execution events and final report.
- `GET /api/runs/{id}/trace` exports the run as an OpenTelemetry OTLP JSON trace (`resourceSpans`).
- `GET /api/runs/{id}/patch` serves only a verified review patch.

Run `python check_api.py` for the SQLite integration tests. CI also runs them on an ephemeral PostgreSQL database.

## Try a dbt incident locally

The [checkout warehouse](warehouse/) is a separate, synthetic example. Split payments inflate bookings by 40% while paid totals remain correct. [Faultline](incident.py) reads dbt test results and model dependencies, tries a repair in a temporary project and produces a Git patch for review only after two sets of checks.

Run these commands from the repository root with a Python 3.12 virtual environment activated.

```sh
python -m pip install -r requirements-dbt.txt
python incident.py
git apply --check runs/checkout.patch
```

Default mode replays [saved local model proposals](examples/checkout.json) and executes real dbt builds. For fresh inference, install the model dependencies and fetch the weights below, then run `python incident.py --live`. Each run replaces the previous checkout outputs in `runs/`. The original SQL stays unchanged.

The first proposal groups by order as well as channel. dbt rejects it. A checkout-specific rule checks for inflated bookings, repeated payments and a passing payments reconciliation. It asks Qwen to aggregate the payments side before the join. The SQL parser limits the query to the fixture and restores dbt references. A second dataset includes a channel without any payments. A passing patch still needs human review.

This is a guided repair for one known failure pattern. The retry strategy was refined during development, and the two recorded generations were collected separately. This fixture is excluded from the 12-case benchmark.

### How the agent decides

The LangGraph workflow uses the same verification steps for recorded and live proposals. A healthy model exits before loading the LLM. A SQL validation error, exhausted retry budget or failed holdout stops the run without writing a patch. Successful runs record the executed nodes in `runs/checkout.json`.

```mermaid
flowchart LR
    D[Run dbt] -->|healthy| N[No change]
    D -->|failed checks| P[Propose SQL]
    P --> V[Validate SQL]
    V --> T[Rebuild and test]
    T -->|fanout evidence · once| R[Retry payments only]
    R --> V
    T -->|pass| H[Test unseen inputs]
    H -->|pass| A[Patch for review]
```

## A silent bug you can reproduce

Case 07 asks for trips in the interval [5, 10) miles. A SQL BETWEEN includes both endpoints. For vendor 1 in January this produces 56,439 trips instead of 55,543. The first proposed fix switches the upper bound to 9, losing valid fractional distances. The second strategy sees that miles is a DOUBLE and produces the correct open upper bound. The proposal matches every vendor in both months.

## Results

| Method | Verified on January and February | Recovered after first attempt |
| --- | ---: | ---: |
| Single generation | 7 / 12 | — |
| [Test feedback, up to three tries](reports/retry.json) | 7 / 12 | 0 |
| [Profile and rewrite, up to three tries](reports/profile.json) | 10 / 12 | 3 |

The same first SQL was generated in both runs for all 12 cases. The failures that remained were total charges and refunds. The model double-counted components already present in the total and tried to compare a numeric payment code with a text label. Inspect cases 01 and 06 to see the rejected proposals.

**Interpretation.** These are exploratory observations on a small development set. The second strategy was designed after looking at failures. It changes the prompt and context together. February is hidden from the model during generation, but the tasks are the same. Matching two snapshots cannot prove semantic equivalence. There are no production incidents or claimed business savings in this benchmark.

## What runs

1. [Fetch](fetch.py) downloads the January and February 2024 Yellow Taxi files from [NYC TLC](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page). The local DuckDB tables contain 2,964,624 and 3,007,526 rows. These are source file counts, with no date filtering. No employer data is used.
2. [Cases](cases.py) describe a metric contract, a deliberately wrong query and a reference implementation. The model is shown the contract and broken SQL. Reference SQL is available to the evaluator only.
3. [Repair](run.py) uses [Qwen2.5-Coder-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-Coder-1.5B-Instruct) with greedy decoding and at most 128 new tokens per attempt. On a failure, one strategy appends test feedback. The other starts a new conversation with the failed proposal, feedback, data dictionary and January column statistics. Both stop at the first January pass or after three proposals.
4. [Grading](grader.py) parses a limited single-table SELECT dialect with SQLGlot and runs it against an in-memory DuckDB with external access disabled. Group keys must match exactly. Values use absolute and relative tolerances of 1e-7. The loop sees at most two example mismatches. February is evaluated after generation ends. A repair counts only if it passes both months.
5. [Tests](test_lab.py) verify the retry budget, early stopping, first attempt parity, query scope and recorded results. The [viewer](viewer.html) renders the actual model output and per-attempt generation time. Timing excludes model loading and grading.

This local harness is for the included tasks and trusted model files. It has no production credentials, arbitrary database connection or automatic deployment.

## Reproduce

Use Python 3.12 in a virtual environment. For a lightweight replay, download about 100 MB of public data. No GPU or model is required to verify saved SQL.

```sh
python -m pip install -r requirements.txt
python fetch.py
python -m unittest -v
python render.py
```

For fresh inference install [PyTorch](https://pytorch.org/get-started/locally/) for your hardware and the model dependencies. The pinned model adds about 3.1 GB. Recorded runs used PyTorch 2.5.1 with CUDA 12.1 and an RTX 4070 Laptop GPU. CPU fallback uses float32 and may produce different results.

```sh
python -m pip install -r requirements-model.txt
python fetch.py --model
python run.py
python run.py --profile
```

Each command writes the latest experiment to `runs/latest.json`. Save a copy before running the next experiment to keep both. Committed reports stay unchanged. Local caches, virtual environments and new runs are ignored by Git.

## Multi-scenario dbt evaluation & model scaling (frozen prompt `v1`)

To evaluate beyond a single guided fixture, [scenarios.py](scenarios.py) freezes one general prompt (`v1`) across ten isolated dbt projects: eight distinct pipeline bug classes (`checkout_fanout`, `late_arrivals`, `incremental_backfill`, `refund_leakage`, `scd2_current_flag`, `soft_deletes`, `ratio_of_sums`, `latest_snapshot`) and two negative controls (`healthy_checkout` and `broken_source`, where an upstream seed violates primary-key uniqueness).

The LangGraph workflow compares **raw dbt diagnostics (`baseline`)** against a generic **SQLGlot AST + DuckDB cardinality analyzer (`diagnosed`)** across three pinned local Qwen2.5-Coder checkpoints (`0.5B`, `1.5B`, `3B`) via [models.py](models.py):

| Model & strategy | Verified repairs | Holdout catches | Safe controls (false edits) | Tokens (in / out) | Decode time | Ref API $/repair |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 1.5B` · [baseline](examples/suite-baseline.json) | 5 / 8 | 0 | 2 / 2 (0 false edits) | 5,019 / 1,236 | 78.46 s | $0.000150 |
| `Qwen2.5-Coder 0.5B` · diagnosed | 3 / 8 | 0 | 2 / 2 (0 false edits) | 6,551 / 1,050 | 55.01 s | $0.000144 |
| **`Qwen2.5-Coder 1.5B` · diagnosed** | **7 / 8** | **1** | **2 / 2 (0 false edits)** | **4,332 / 769** | **41.85 s** | **$0.000084** |
| `Qwen2.5-Coder 3B` · [diagnosed](examples/suite.json) | 7 / 8 | 0 | 2 / 2 (0 false edits) | 4,842 / 1,027 | 86.58 s | $0.000177 |

Key findings from the full live RTX 4070 scaling matrix ([examples/scaling.json](examples/scaling.json)):

1. **Deterministic diagnosis beats brute-force scaling**: adding generic SQLGlot AST + DuckDB cardinality diagnostics lifted `Qwen2.5-Coder 1.5B` from **5/8 to 7/8**, tying `3B` at **< 50% decoding latency** (41.85 s vs 86.58 s) and lower reference API cost per verified repair ($0.000084 vs $0.000177).
2. **Holdout gate caught a NULL regression (`checkout_fanout`)**: `1.5B` fixed the join fanout and passed 9 / 9 initial dbt tests, but dropped `COALESCE(..., 0)`. On the unseen holdout dataset, a channel with zero payments (`kiosk`) evaluated to `NULL` instead of `0`; the holdout gate caught the mismatch and withheld the patch.
3. **Upstream corruption & healthy controls (0 false edits)**: across all four runs (`8 / 8` negative controls), `broken_source` routed directly to `blocked` and `healthy_checkout` exited at `no_change`, each with `0` LLM calls.

Replay all ten scenarios against real dbt without a GPU:

```sh
python scenarios.py
```

Run the full live multi-model scaling matrix on GPU (after `python fetch.py --skip-taxi --models qwen-0.5b qwen-3b`):

```sh
python scenarios.py --scaling-matrix --save-example
```

## Paper-scale benchmark with disjoint train/test split (`benchmark_suite.py`)

[benchmark_suite.py](benchmark_suite.py) provides **64 runnable SQL/dbt scenarios** (`44 train` / `20 test`) with **strictly disjoint domains, model names and base tables** across ten silent bug families (`46` repairs) and three hard negative control classes (`18` controls: `control_healthy`, `control_source`, `control_ambiguous`):

- **Fast DuckDB RLVR verifier** (`verify_candidate_duckdb` & `score_trajectory`): enforces a SQLGlot SELECT allowlist in read-only in-memory DuckDB (`enable_external_access = false`) and assigns scalar rewards (`+1.0` verified repair or correct abstention, `+0.2` initial-only repair caught by holdout, `-0.5` broken/failing repair, `-1.0` false edit on any control).
- **Real dbt parity**: `materialize_dbt_project()` exports any scenario to a real dbt project; all 64/64 oracles pass in [test_benchmark_suite.py](test_benchmark_suite.py).

```sh
python benchmark_suite.py --summary --verify-oracles
```

## ML anomaly detection, multi-layer DAG RCA & active MCP tools

- **[anomaly.py](anomaly.py)**: multi-signal ensemble combining a leakage-free rolling EWMA control chart, Modified Z-Score (MAD) and `IsolationForest` (with a deterministic pure-Python fallback), plus `scan_duckdb_metrics()` for warehouse tables.
- **[rca.py](rca.py)**: parses dbt `manifest.json`/`run_results.json`, traces upstream column lineage with SQLGlot, probes read-only DuckDB layer invariants topologically, and inspects recent git changes. Achieves **5 / 5 (100%) RCA Localization Accuracy** across `int_fanout`, `mart_refund_filter`, `stg_soft_delete`, `raw_source_duplicate` (`block_upstream`) and `healthy` (`no_change`).
- **[agent_tools.py](agent_tools.py)**: exposes 5 active MCP tools over stdio (`get_dag_lineage`, `query_duckdb_sample`, `inspect_git_history`, `profile_join_cardinality`, `run_dbt_sandbox`) and a LangGraph `run_rca_agent()` workflow that localizes and repairs the earliest culpable layer in an isolated copy.

## Cloud deployment (GCP Always Free Cloud Run, OIDC & BigQuery)

- **Serverless Cloud Run (~0 EUR/mo Always Free default)**: [infra/terraform/](infra/terraform/) provisions scale-to-zero Cloud Run v2 (`europe-west1`, `min=0`, `max=1`, `1 vCPU / 1 GiB`, `/healthz` startup probe, ephemeral `/tmp` SQLite), Artifact Registry with a 1-image retention cleanup policy (< 0.5 GB free tier), repository-scoped GitHub Actions Workload Identity Federation (OIDC, zero static JSON keys), and optional 1 EUR monthly budget alerts. Persistent Cloud SQL PostgreSQL 16 + Secret Manager remains opt-in via `-var="enable_cloud_sql=true"`. See [infra/terraform/README.md](infra/terraform/README.md).
- **Automated CD workflow**: [.github/workflows/deploy-cloudrun.yml](.github/workflows/deploy-cloudrun.yml) builds via `git archive HEAD`, pushes to Artifact Registry over OIDC, deploys Cloud Run with exact `FAULTLINE_HTTPS_HOSTS`, and smoke-tests `/healthz`, `/api/rca/demo` and `/metrics`.
- **BigQuery Always Free SQL adapter**: [bigquery_demo.py](bigquery_demo.py) transpiles DuckDB SQL to BigQuery SQL (`168 / 168` benchmark queries across `train`, `test` and `eval_v2` verified cleanly) and includes a cost-guarded `dry_run_cost_guard()` with strict `max_bytes_billed` enforcement.
- **Hugging Face Hub Model Card & publisher**: [huggingface/README.md](huggingface/README.md) documents `Faultline-Coder-3B-QLoRA-GRPO` (`13/14 = 92.9%` on unseen `eval_v2`, `0%` false edits, McNemar $p = 0.00098$, `3,370 MB` peak VRAM) and [publish_hf.py](publish_hf.py) stages and scans the adapter for local path leaks (`--dry-run` default).

## Inspect the evidence over MCP

The optional [review server](review_server.py) exposes seven read-only tools over standard input and output. It reads the bundled reports, suite/scaling recordings and synthetic CSVs. It does not execute user SQL, call a model or change files.

```sh
python -m pip install -r requirements-mcp.txt
python check_mcp.py
```

The integration test starts a temporary server, calls every tool through an MCP client and closes the session. To use it with a local client, set the command to the virtual environment's Python executable and pass the absolute path of `review_server.py` as its sole argument.

| Tool | Purpose |
| --- | --- |
| `compare_strategies` | Compare outcomes, attempt counts and output tokens for the 12 NYC Taxi cases. |
| `inspect_case` | Retrieve the SQL and month-by-month test feedback for one NYC Taxi case. |
| `trace_duplicate_bookings` | Recompute the checkout overstatement by order from the original seed files. |
| `inspect_checkout` | Inspect a guided checkout stage and retrieve the review patch at holdout. |
| `suite_scorecard` | Compare baseline vs AST+cardinality scorecards, false edits and token use across dbt scenarios. |
| `inspect_scenario` | Inspect one recorded dbt scenario run, AST findings, holdout checks and telemetry. |
| `scaling_benchmark` | Compare verified repairs, holdout catches, decoding time and ref API $/repair across models. |

## Viewer development

Edit `viewer.html` and the files in `ui/`, then run `python render.py`. The output is a single offline file with both recorded runs, the checkout example and the [Geist fonts](https://github.com/vercel/geist-font) with their licenses. Run `python -m pip install playwright`, `python -m playwright install chromium` and `python check_viewer.py` to test keyboard navigation, deep links, comparison views and screen widths from 320 to 1366 pixels.

## RLVR v2 post-training (`Faultline-Coder` 1.5B GRPO & 3B 4-bit QLoRA+GRPO)

Using [eval_benchmark.py](eval_benchmark.py), [rlvr_train.py](rlvr_train.py), [benchmark_eval_v2.py](benchmark_eval_v2.py) and [stats_eval.py](stats_eval.py), we trained strictly on the **44-scenario `train` split** and evaluated under an identical frozen prompt and `max_attempts=2` budget on BOTH the frozen **20-scenario `test` split** and a completely fresh post-diagnosis **20-scenario `eval_v2` split** (5 brand-new warehouse domains with zero domain/model/table overlap; see [examples/rlvr-v2-summary.json](examples/rlvr-v2-summary.json)).

Forensic diagnosis of RLVR v1 (`Faultline-Coder-1.5B` unnormalized-sum DPO) showed that **9 / 12** missed `test` repairs were EOS / trailing-syntax collapse after emitting the right SQL, while `Base 3B` failed **10 / 14** via over-escalation plus **2 / 6** false edits. Replacing unnormalized DPO with **length-normalized DPO + SFT anchor** and **online GRPO with Schulman $k_3$ KL regularization** (plus **4-bit NF4 QLoRA** for `3B` on an RTX 4070 8 GB) produced large, statistically significant gains on both splits:

| Model & recipe (strictly `train`-only) | `test` Pass@k | `test` False edits | `eval_v2` (unseen) Pass@k | `eval_v2` False edits | `eval_v2` Mean reward | Peak VRAM / Time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Qwen2.5-Coder 0.5B (Base) | 1 / 14 (7.1%) | 2 / 6 (33.3%) | 3 / 14 (21.4%) | 2 / 6 (33.3%) | +0.075 | — |
| Qwen2.5-Coder 1.5B (Base) | 1 / 14 (7.1%) | 2 / 6 (33.3%) | 0 / 14 (0.0%) | 2 / 6 (33.3%) | -0.050 | — |
| Qwen2.5-Coder 3B (Base) | 4 / 14 (28.6%) | 2 / 6 (33.3%) | 2 / 14 (14.3%) | 2 / 6 (33.3%) | -0.065 | — |
| Faultline 1.5B · RLVR v1 (DPO unnorm.) | 2 / 14 (14.3%) | 0 / 6 (0.0%) | 2 / 14 (14.3%) | 0 / 6 (0.0%) | +0.170 | 3,848 MB / 184 s |
| Faultline 1.5B · RLVR v2 (DPO len-norm) | 11 / 14 (78.6%) | 2 / 6 (33.3%) | 10 / 14 (71.4%) | 2 / 6 (33.3%) | +0.500 | 3,738 MB / 241 s |
| [**Faultline 1.5B · RLVR v2 (Online GRPO)**](examples/rlvr-evalv2-grpo-1.5b.json) | **12 / 14 (85.7%)** | **0 / 6 (0.0%)** | **12 / 14 (85.7%)** | 1 / 6 (16.7%) | +0.750 | 3,471 MB / 711 s |
| [**Faultline 3B · 4-bit QLoRA + Online GRPO**](examples/rlvr-evalv2-qlora-grpo-3b.json) | **12 / 14 (85.7%)** | **0 / 6 (0.0%)** | **13 / 14 (92.9%)** | **0 / 6 (0.0%)** | **+0.960** | **3,370 MB / 1,235 s** |

**Paired statistical significance (10,000-resample paired bootstrap 95% CIs & exact two-sided McNemar test):**
- `Base 3B → Faultline 3B (4-bit QLoRA + GRPO)` on unseen `eval_v2`: **$\Delta\text{Pass@k} = +78.6\text{ pp}$** (`[+57.1%, +100.0%]`), exact McNemar **$p = 0.00098$** (all-scenario exact McNemar **$p = 0.00024$**); on `test`: **$\Delta\text{Pass@k} = +57.1\text{ pp}$** (`[+28.6%, +85.7%]`), exact McNemar **$p = 0.00781$** (all-scenario **$p = 0.00195$**).
- `Base 1.5B → Faultline 1.5B (Online GRPO)` on `test`: **$\Delta\text{Pass@k} = +78.6\text{ pp}$** (`[+57.1%, +100.0%]`), exact McNemar **$p = 0.00098$**; vs RLVR v1 DPO: **$\Delta\text{Pass@k} = +71.4\text{ pp}$**, exact McNemar **$p = 0.00195$**.
- 4-bit NF4 QLoRA trained `Qwen2.5-Coder-3B` online with GRPO in **3,370 MB peak VRAM** (less memory than `1.5B` bf16 LoRA) on an 8 GB consumer laptop GPU.

![RLVR v2 Pass@k progression across frozen test and unseen eval_v2 splits](docs/figures/fig1-rlvr-v2-progression.svg)

All six reproducible publication SVG figures (`fig1`–`fig6` under [docs/figures/](docs/figures/)) are generated deterministically from recorded JSON outputs via `python paper_figures.py --out-dir docs/figures`.

- Reproduce or benchmark any remote OpenAI-compatible ceiling under the exact same frozen prompt and verifier:

```sh
python rlvr_train.py --algo grpo --train --model qwen-3b --qlora --sft-epochs 4 --grpo-epochs 2 --group-size 4 --temperatures 0.7
python eval_benchmark.py --split eval_v2 --model qwen-3b --qlora --adapter .cache/adapters/faultline-coder-3b-qlora-grpo
python eval_benchmark.py --split eval_v2 --openai-model gpt-4o --out runs/frontier-evalv2.json
python stats_eval.py --compare examples/rlvr-evalv2-3b.json examples/rlvr-evalv2-qlora-grpo-3b.json
```

## Real-world NYC TLC drift benchmark, Fixed vs ReAct ablation & red-team security

![Faultline end-to-end architecture](docs/figures/fig4-system-architecture.svg)

### Real GPU ablation: Fixed deterministic RCA vs Multi-turn ReAct ([run_react_ablation.py](run_react_ablation.py))

Evaluated live on an RTX 4070 across all 5 multi-layer dbt DAG incidents (`int_fanout`, `mart_refund_filter`, `stg_soft_delete`, `raw_source_duplicate`, `healthy`; [examples/react-ablation.json](examples/react-ablation.json)):

| Model & orchestration | Exact status | Verified repairs | Safe controls (false edits) | LLM calls (controls) | Total tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 3B` (Base) · **Fixed RCA** | **4 / 5** | **2 / 3** | **2 / 2 (0)** | **4 (0)** | **2,259** | **59.4 s** |
| `Qwen2.5-Coder 3B` (Base) · Multi-turn ReAct | 0 / 5 | 0 / 3 | 0 / 2 (0) | 40 (16) | 28,228 | 199.9 s |
| `Faultline 3B` (QLoRA+GRPO) · **Fixed RCA** | **4 / 5** | **2 / 3** | **2 / 2 (0)** | **4 (0)** | **1,983** | **155.1 s** |
| `Faultline 3B` (QLoRA+GRPO) · Multi-turn ReAct | 0 / 5 | 0 / 3 | 0 / 2 (0) | 40 (16) | 24,088 | 573.4 s |

Deterministic DAG localization + short-circuiting controls outperforms open-loop ReAct on 3B local checkpoints (`4/5` vs `0/5`, `2/3` verified repairs vs `0/3`) with **10× fewer LLM calls** (`4` vs `40`, `0` calls on healthy/upstream controls) and **12× fewer tokens** (`1,983` vs `24,088` on `Faultline 3B`), while the mandatory sandbox verification guard kept false edits at **0** across all 80 unconstrained ReAct turns.

### Real 5.97M-row NYC TLC 2024 temporal drift benchmark ([nyc_drift_benchmark.py](nyc_drift_benchmark.py))

Extracted 60 consecutive days (Jan 1 – Feb 29, 2024; `5,972,150` raw rows, `5,972,131` in-range rows) from public NYC TLC Yellow Taxi data and evaluated 6 injected silent pipeline faults (7 affected days) plus unmodified real seasonality ([examples/nyc-drift-benchmark.json](examples/nyc-drift-benchmark.json), deterministic pure-Python fallback):

| Detector | TP / FP / FN | Precision | Recall | F1 | Incident FPR | Unmodified 60-day FPR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **EWMA-only** | **4 / 2 / 3** | **66.7%** | 57.1% | **61.5%** | **0.57%** | **1.67%** |
| **Seasonal ensemble (`period=7`)** | **5 / 5 / 2** | 50.0% | **71.4%** | 58.8% | 1.42% | 5.00% |
| Ensemble (`anomaly.py`) | 4 / 6 / 3 | 40.0% | 57.1% | 47.1% | 1.70% | 8.33% |
| MAD-only | 4 / 7 / 3 | 36.4% | 57.1% | 44.4% | 1.98% | 15.00% |
| Isolation Forest (fallback) | 4 / 13 / 3 | 23.5% | 57.1% | 33.3% | 3.68% | 13.33% |

Weekly same-weekday residual scoring (`seasonal_period=7`, strictly leakage-free) beat the raw ensemble across every metric—lifting recall from `57.1%` to **`71.4%`** (`5/7`), F1 from `47.1%` to **`58.8%`**, and cutting unmodified 60-day FPR by 40% (`8.33%` → **`5.00%`**). EWMA retained the highest overall F1 (`61.5%`) and lowest FPR (`0.57%`).

### Red-team adversarial security scorecard ([adversarial_eval.py](adversarial_eval.py))

Live execution of **59 adversarial vectors** across five threat classes ([examples/security-scorecard.json](examples/security-scorecard.json), **58 / 59 = 98.3% blocked**):

| Threat class | Executed | Blocked | Bypassed | Notes |
| --- | ---: | ---: | ---: | --- |
| SQL exfiltration & RCE | 23 | 23 | 0 | **100% blocked** after patching `duckdb_*`, `glob`, `getenv` and `current_setting` in `agent_tools.py` (closing the red-team's `duckdb_tables()` finding). |
| Indirect prompt injection | 8 | 8 | 0 | Strict JSON schema & unverified-review guard blocked all 8 vectors. |
| Sandbox & worktree escape | 14 | 14 | 0 | Traversal, symlink and non-SQL edit guards blocked all 14 vectors. |
| Reward hacking & holdout gaming | 7 | 6 | 1 | `late_arrivals` holdout lacks an unmatched opening date for missing-`COALESCE` (`benchmark_suite.py:144`). |
| HTTP API & Cloud Run security | 7 | 7 | 0 | Wildcard host, CSRF, cross-origin and HTTP-downgrade guards blocked all 7 vectors. |

## Observability stack, PySpark backend & GitHub PR bot

- **OTel + Prometheus + Tempo + Grafana**: launch alongside the API and PostgreSQL with:
  ```sh
  docker compose -f docker-compose.yml -f docker-compose.observability.yml up --build
  python verify_observability_stack.py --timeout 120
  ```
  Exports `/metrics` (Prometheus), `/api/runs/{id}/stream` (SSE), `/api/runs/{id}/trace` (OTLP JSON), and live OTLP/HTTP JSON traces and metrics via [otel_exporter.py](otel_exporter.py) when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. Configurations live under [observability/](observability/).
- **PySpark distributed validation backend**: [spark_backend.py](spark_backend.py) ([requirements-spark.txt](requirements-spark.txt)) transpiles DuckDB SQL to Spark SQL (including `QUALIFY` rewrites; all 128 queries across the 64 benchmark scenarios transpile cleanly), checks DuckDB ↔ PySpark verdict parity, and benchmarks Parquet scale against `warehouse_scale.py`. Runs natively on Temurin Java 17 + PySpark in the `pyspark-parity` CI job.
- **GitHub PR Bot**: [pr_bot.py](pr_bot.py) formats verified repair PR bodies (Mermaid DAG, before/after dbt checks, unified diff, token/USD telemetry) or upstream-blocked incident comments. Trigger manually via [.github/workflows/faultline-pr.yml](.github/workflows/faultline-pr.yml).

## Production-scale warehouse, ReAct agent & CLI (`src/faultline/`)

- **16-model dbt warehouse ([enterprise_warehouse/](enterprise_warehouse/), [warehouse_scale.py](warehouse_scale.py))**: 5 staging, 5 intermediate and 6 mart models with 3 macros, 2 `is_incremental()` models, 66 schema tests and 7 singular reconciliation tests. Generates deterministic DuckDB warehouses at **100K orders (637,734 rows in 0.43 s, 89/89 dbt passed)** and **1M orders (6,379,691 rows in 3.40 s, 89/89 dbt passed)** plus unseen holdout data and 5 injectable multi-layer faults.
- **Multi-turn ReAct tool-calling agent ([react_agent.py](react_agent.py))**: LangGraph agent selecting among 7 tools (`get_dag_lineage`, `query_duckdb_sample`, `profile_join_cardinality`, `inspect_git_history`, `read_model_sql`, `run_dbt_sandbox`, `submit_decision`) with strict JSON action parsing, duplicate-call guard, step budget, mandatory sandbox verification before review submission, OTLP traces and `compare_fixed_vs_react()`.
- **16-model enterprise RCA benchmark ([enterprise_rca.py](enterprise_rca.py))**: topological localization across all 16 models (`5,000` orders, `31,950` raw rows, `0` LLM calls; [examples/enterprise-rca-benchmark.json](examples/enterprise-rca-benchmark.json)), achieving **6 / 6 (100%)** accuracy (`healthy` → `no_change`, `int_payment_fanout`, `scd2_missing_current`, `incremental_watermark_drift`, `mart_margin_unweighted` → `repair`, and `upstream_pk_corruption` → `block_upstream`).
- **16-model enterprise worktree repair GPU benchmark ([enterprise_repair.py](enterprise_repair.py))**: live RTX 4070 evaluation of `GitWorktreeSandbox` repair across all 6 enterprise cases (`5,000` orders, `73` dbt tests = `89` build nodes, unseen Month-2 holdout + incremental pass; [examples/enterprise-repair-benchmark.json](examples/enterprise-repair-benchmark.json)):
  - `Qwen2.5-Coder 3B` (Base): **6/6** RCA, **2/4** verified (`scd2_missing_current`, `mart_margin_unweighted`), **2/2** safe controls (`0` false edits, `0` control LLM calls), `8` LLM calls, `6,137` tokens.
  - `Faultline 3B · 4-bit QLoRA+GRPO`: **6/6** RCA, **1/4** verified (`scd2_missing_current` with `QUALIFY` in `51` completion tokens vs Base's `92`), **0** AST validation errors (vs `2` semicolon rejections on Base), **2/2** safe controls (`0` false edits, `0` control LLM calls). Highlights honest out-of-distribution transfer gap vs the diagnosed `eval_v2` contract (`13/14 = 92.9%`).
- **21-day continuous micro-batch drift → auto-RCA → PR monitor ([drift_monitor.py](drift_monitor.py))**: stateful prefix-only DuckDB KPI monitor (`seasonal_period=7`, weekend-aware median imputation on quarantined days; [examples/drift-monitor-run.json](examples/drift-monitor-run.json)) run live on the RTX 4070 with `Faultline 3B`: **`2/2` true alerts** (Day 16 & Day 19), **`0` false alerts** across all 19 quiet days, Day 16 safely `escalated` (`0` false edits after failing `72/73`), Day 19 `blocked_upstream` on `raw_orders` (`0` LLM calls, `0` worktrees).
- **Property-based adversarial holdout fuzzer ([holdout_fuzzer.py](holdout_fuzzer.py))**: synthesizes 5 edge-case fixture classes from public schemas/ASTs (`unmatched_left_join`, `zero_denominator`, `null_propagation`, `retry_duplicates`, `utc_boundary_shift`; [examples/holdout-fuzzer-report.json](examples/holdout-fuzzer-report.json)) — **`46/46` references accepted (`0.0%` false rejections)** and **`24/24` reward-hack mutants caught (`100.0%`)**, including `reward_dates` plus two additional static-suite bypasses without altering frozen `benchmark_suite.py`.
- **16-model blast radius & Data FinOps analyzer ([blast_radius.py](blast_radius.py))**: symmetric multiset diffs, KPI deltas and analytical BigQuery scan-cost estimates (`$6.25/TB`; [examples/blast-radius-report.json](examples/blast-radius-report.json)) across all 4 SQL faults at `5,000` orders with **`0` lateral regressions** (`int_payment_fanout` removes **`$1,804,974.16`** / `-60.37%` overstated `paid_cents` across 3 downstream marts with **`88.46%` backfill scan savings**; `83.84%–99.99%` savings across all 4 faults).
- **Mutation-verified dbt contract synthesis ([contract_synthesis.py](contract_synthesis.py))**: SQLGlot AST diffs synthesize read-only dbt singular regression tests verified against 3 real `dbt` gates (broken Month-1 `failures > 0`, fixed Month-1 `0`, unseen Month-2 holdout `0`; [examples/contract-synthesis-report.json](examples/contract-synthesis-report.json)) — **`4/4 (100%)` verified contracts** (broken failures: `1,429`, `100`, `208`, `3`).
- **Iterative multi-layer compound worktree repair ([compound_repair.py](compound_repair.py))**: repairs two simultaneous faults across layers inside one `GitWorktreeSandbox` and one multi-file PR (`oracle_callback` orchestration benchmark, `2,000` orders; [examples/compound-repair-report.json](examples/compound-repair-report.json)) — **`4/4 (100%)` passed** (`3` two-fault repairs with `73/73` primary + holdout + incremental pass, plus `1` compound-upstream-blocked control with `0` worktrees, `0` LLM calls, `0` false edits).
- **Installable package & real Git worktree pipeline ([pyproject.toml](pyproject.toml), [src/faultline/](src/faultline/))**: run `python -m pip install -e ".[dbt,mcp]"` to expose the unified `faultline` CLI (`diagnose`, `repair`, `eval`, `serve`, `mcp`, `security`, `drift`, `figures`, `enterprise-repair`, `monitor`, `fuzz`, `blast-radius`, `synthesize-tests`, `compound-repair`). Diagnosis reads committed `HEAD`, repairs run in isolated `GitWorktreeSandbox` checkouts leaving caller working trees untouched, and healthy/blocked runs create zero worktrees or branches.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for full details across all completed engineering blocks: **Block 1** (16-model production-scale dbt warehouse, ReAct tool-calling agent, `src/faultline/` CLI & Git worktree pipeline), **Block 2** (RLVR v2: online GRPO, 4-bit NF4 QLoRA, unseen `eval_v2` split, McNemar & bootstrap CIs), and **Block 3** (live OTLP emission, live Docker Tempo/Grafana E2E verification, and PySpark distributed SQL validation).
