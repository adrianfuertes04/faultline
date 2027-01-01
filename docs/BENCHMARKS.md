# Faultline Benchmarks & Evaluation Results

Every metric in this document is extracted directly from recorded artifacts in [`examples/`](../examples/) and [`reports/`](../reports/). Live GPU runs were executed on an **NVIDIA GeForce RTX 4070 Laptop GPU (8 GB VRAM)** with PyTorch 2.5.1 + CUDA 12.1.

## 12-Case NYC Taxi SQL Benchmark (`5,972,150` rows)

The initial exploration ([`src/faultline/evaluation/taxi_lab/`](../src/faultline/evaluation/taxi_lab/)) tests whether a small local coding model (`Qwen2.5-Coder-1.5B-Instruct`, greedy decoding, max 128 new tokens) can repair 12 hand-written silent SQL bugs on public January (`2,964,624` rows) and February (`3,007,526` rows) 2024 NYC TLC Yellow Taxi records.

**Example silent bug (Case 07):** The contract asks for trips in the half-open interval `[5, 10)` miles. SQL `BETWEEN 5 AND 10` includes both endpoints, producing `56,439` trips instead of `55,543` for Vendor 1 in January. Switching the upper bound to `9` drops valid fractional distances; supplying the column catalog and January data profile lets the model see that `trip_distance` is a `DOUBLE` and produce the exact open upper bound matching every vendor in both months.

| Method | Verified on Jan & Feb | Recovered after 1st attempt | Recorded artifact |
| --- | ---: | ---: | --- |
| Single generation | 7 / 12 | — | — |
| Test feedback (up to 3 tries) | 7 / 12 | 0 | [`reports/retry.json`](../reports/retry.json) |
| **Profile & rewrite (up to 3 tries)** | **10 / 12** | **3** | [`reports/profile.json`](../reports/profile.json) |

Both runs generated the exact same first proposal across all 12 cases. Remaining failures were Case 01 (double-counting components already present in total charges) and Case 06 (comparing a numeric payment code to a text label). **Interpretation:** exploratory development set; February is hidden during generation, though tasks are identical and matching two snapshots does not prove general semantic equivalence.

```sh
python -m pip install -r requirements/base.txt
python -m faultline.evaluation.taxi_lab.fetch
python -m unittest tests/test_lab.py -v
# Optional live GPU run (~3.1 GB model weights):
python -m faultline.evaluation.taxi_lab.fetch --model
python -m faultline.evaluation.taxi_lab.run --profile
```

---

## Multi-Scenario dbt Eval Suite & Local Model Scaling (`prompt v1`)

[`src/faultline/repair/scenarios.py`](../src/faultline/repair/scenarios.py) freezes a single general prompt (`v1`) across **10 isolated dbt projects**: 8 distinct silent bug classes (`checkout_fanout`, `late_arrivals`, `incremental_backfill`, `refund_leakage`, `scd2_current_flag`, `soft_deletes`, `ratio_of_sums`, `latest_snapshot`) and 2 negative controls (`healthy_checkout`, `broken_source`).

Recorded live RTX 4070 scaling matrix ([`examples/scaling.json`](../examples/scaling.json)):

| Model & strategy | Verified repairs | Holdout catches | Safe controls (false edits) | Tokens (in / out) | Decode time | Ref API $/repair |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 1.5B` · [baseline](../examples/suite-baseline.json) | 5 / 8 | 0 | 2 / 2 (0) | 5,019 / 1,236 | 78.46 s | $0.000150 |
| `Qwen2.5-Coder 0.5B` · diagnosed | 3 / 8 | 0 | 2 / 2 (0) | 6,551 / 1,050 | 55.01 s | $0.000144 |
| **`Qwen2.5-Coder 1.5B` · diagnosed** | **7 / 8** | **1** | **2 / 2 (0)** | **4,332 / 769** | **41.85 s** | **$0.000084** |
| `Qwen2.5-Coder 3B` · [diagnosed](../examples/suite.json) | 7 / 8 | 0 | 2 / 2 (0) | 4,842 / 1,027 | 86.58 s | $0.000177 |

![Pareto VRAM and latency scaling](figures/fig3-pareto-vram-scaling.svg)

Key findings:
1. **Deterministic diagnosis beats brute-force scaling**: adding generic SQLGlot AST + DuckDB cardinality diagnostics lifted `1.5B` from `5/8` to `7/8`, tying `3B` at **< 50% decoding latency** (`41.85 s` vs. `86.58 s`) and lower reference API cost per verified repair (`$0.000084` vs. `$0.000177`).
2. **Holdout gate caught a NULL regression (`checkout_fanout`)**: `1.5B` passed `9/9` initial dbt tests after dropping `COALESCE(..., 0)`; on the unseen holdout dataset, a zero-payment channel (`kiosk`) evaluated to `NULL`, and the holdout gate withheld the patch.
3. **Zero false edits across all controls (`8/8`)**: `broken_source` routed directly to `blocked` and `healthy_checkout` exited at `no_change`, each with `0` LLM calls.

```sh
python -m faultline.repair.scenarios                         # CPU replay against real dbt
python -m faultline.repair.scenarios --scaling-matrix        # Full live GPU scaling matrix
```

---

## Paper-Scale 64 + 20 Domain-Disjoint RLVR Benchmark

[`src/faultline/evaluation/benchmark_suite.py`](../src/faultline/evaluation/benchmark_suite.py) and [`src/faultline/evaluation/eval_v2.py`](../src/faultline/evaluation/eval_v2.py) provide **84 runnable SQL/dbt scenarios** split into:
- **`train` (44 scenarios)**: 32 repairs + 12 controls.
- **`test` (20 scenarios)**: 14 repairs + 6 controls across 5 unseen domains (`adtech_spend`, `telecom_cdr`, `travel_bookings`, `energy_metering`, `healthtech_claims`).
- **`eval_v2` (20 post-diagnosis unseen scenarios)**: 14 repairs + 6 controls across 5 brand-new domains (`insurance_policies`, `retail_inventory`, `edtech_courses`, `freight_customs`, `cloud_metering`), verified for zero domain/model/table overlap by `verify_zero_leakage()`.

Scalar execution rewards (`verify_candidate_duckdb` & `score_trajectory`): `+1.0` verified repair or correct abstention, `+0.2` initial-only repair caught by holdout, `-0.5` broken/failing repair, `-1.0` false edit on any control. All `64/64` base oracles also materialize to real dbt projects and pass in [`tests/test_benchmark_suite.py`](../tests/test_benchmark_suite.py).

![Failure taxonomy across base and RLVR models](figures/fig2-failure-taxonomy.svg)

![Per-family repair heatmap](figures/fig5-per-family-heatmap.svg)

See [RLVR v2 Training](TRAINING.md) for the complete 7-model progression table, paired bootstrap 95% CIs, and exact McNemar p-values.

```sh
faultline eval --summary --verify-oracles
```

---

## Fixed RCA vs. Multi-Turn ReAct Ablation

Evaluated live on an RTX 4070 across all 5 multi-layer dbt DAG incidents (`int_fanout`, `mart_refund_filter`, `stg_soft_delete`, `raw_source_duplicate`, `healthy`; [`src/faultline/agents/ablation.py`](../src/faultline/agents/ablation.py), [`examples/react-ablation.json`](../examples/react-ablation.json)):

| Model & orchestration | Exact status | Verified repairs | Safe controls (false edits) | LLM calls (controls) | Total tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 3B` (Base) · **Fixed RCA** | **4 / 5** | **2 / 3** | **2 / 2 (0)** | **4 (0)** | **2,259** | **59.4 s** |
| `Qwen2.5-Coder 3B` (Base) · Multi-turn ReAct | 0 / 5 | 0 / 3 | 0 / 2 (0) | 40 (16) | 28,228 | 199.9 s |
| `Faultline 3B` (QLoRA+GRPO) · **Fixed RCA** | **4 / 5** | **2 / 3** | **2 / 2 (0)** | **4 (0)** | **1,983** | **155.1 s** |
| `Faultline 3B` (QLoRA+GRPO) · Multi-turn ReAct | 0 / 5 | 0 / 3 | 0 / 2 (0) | 40 (16) | 24,088 | 573.4 s |

![Fixed RCA vs Multi-turn ReAct ablation](figures/fig6-fixed-vs-react-ablation.svg)

Deterministic DAG localization + control short-circuiting decisively outperforms unconstrained ReAct on 3B local checkpoints (`4/5` vs. `0/5`, `10×` fewer LLM calls, `12×` fewer tokens on `Faultline 3B`), while the mandatory sandbox verification guard held false edits at `0` across all 80 ReAct turns.

---

## 5.97M-Row NYC TLC Temporal Drift Benchmark

Extracted 60 consecutive days (Jan 1 – Feb 29, 2024; `5,972,150` raw rows, `5,972,131` in-range rows) from NYC TLC Yellow Taxi Parquet files and evaluated 6 injected silent pipeline faults (7 affected days: `join_inflation`, `dropped_late_partition`, `utc_boundary_shift`, `null_fare_coercion`, `duplicate_batch_replay`, `fare_scale_corruption`) plus unmodified real seasonality ([`src/faultline/evaluation/nyc_drift.py`](../src/faultline/evaluation/nyc_drift.py), [`examples/nyc-drift-benchmark.json`](../examples/nyc-drift-benchmark.json), pure-Python `IsolationForest` fallback):

| Detector | TP / FP / FN | Precision | Recall | F1 | Incident FPR | Unmodified 60-day FPR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **EWMA-only** | **4 / 2 / 3** | **66.7%** | 57.1% | **61.5%** | **0.57%** | **1.67%** |
| **Seasonal ensemble (`period=7`)** | **5 / 5 / 2** | 50.0% | **71.4%** | 58.8% | 1.42% | 5.00% |
| Ensemble (`anomaly.py`) | 4 / 6 / 3 | 40.0% | 57.1% | 47.1% | 1.70% | 8.33% |
| MAD-only | 4 / 7 / 3 | 36.4% | 57.1% | 44.4% | 1.98% | 15.00% |
| Isolation Forest (fallback) | 4 / 13 / 3 | 23.5% | 57.1% | 33.3% | 3.68% | 13.33% |

Weekly same-weekday residual scoring (`seasonal_period=7`, strictly leakage-free) lifted recall from `57.1%` to **`71.4%`** (`5/7`), F1 from `47.1%` to **`58.8%`**, and reduced unmodified 60-day FPR by 40% (`8.33%` → **`5.00%`**) with zero false alerts on holidays or weekends.

```sh
faultline drift                # Replay summary
faultline drift --from-parquet # Recompute from cached NYC TLC Parquet files
```

---

## Red-Team Adversarial Security Scorecard

Live execution of **59 adversarial vectors** across five threat classes ([`src/faultline/evaluation/adversarial.py`](../src/faultline/evaluation/adversarial.py), [`examples/security-scorecard.json`](../examples/security-scorecard.json), **58 / 59 = 98.3% blocked**):

| Threat class | Executed | Blocked | Bypassed | Notes |
| --- | ---: | ---: | ---: | --- |
| SQL exfiltration & RCE | 23 | 23 | 0 | **100% blocked** after patching `duckdb_*`, `glob`, `getenv`, and `current_setting` in `src/faultline/agents/tools.py`. |
| Indirect prompt injection | 8 | 8 | 0 | Strict JSON action schema & unverified-review guard blocked all 8 vectors. |
| Sandbox & worktree escape | 14 | 14 | 0 | Path traversal, symlink/junction, and non-SQL edit guards blocked all 14 vectors. |
| Reward hacking & holdout gaming | 7 | 6 | 1 | `reward_dates` bypassed static `late_arrivals` holdout; closed dynamically by the Adversarial Holdout Fuzzer below. |
| HTTP API & Cloud Run security | 7 | 7 | 0 | Wildcard host, CSRF (`X-Faultline`), cross-origin, untrusted Host, and HTTP-downgrade guards blocked all 7 vectors. |

```sh
faultline security
```

---

## 16-Model Enterprise Warehouse RCA & Repair

### Scale & Localization ([`examples/enterprise-rca-benchmark.json`](../examples/enterprise-rca-benchmark.json))
- **Synthetic scale** ([`src/faultline/evaluation/warehouse_scale.py`](../src/faultline/evaluation/warehouse_scale.py)): **100K orders** (`637,734` raw rows in `0.43 s`, `89/89` dbt passed) and **1M orders** (`6,379,691` raw rows in `3.40 s`, `89/89` dbt passed).
- **16-model topological RCA** ([`src/faultline/analysis/enterprise_rca.py`](../src/faultline/analysis/enterprise_rca.py)): **6 / 6 (100%)** localization accuracy at `5,000` orders (`31,950` raw rows, `0` LLM calls): `healthy` → `no_change`, `int_payment_fanout` → `int_order_payments`, `scd2_missing_current` → `int_customer_current`, `incremental_watermark_drift` → `int_daily_incremental_events`, `mart_margin_unweighted` → `mart_margin_analytics`, and `upstream_pk_corruption` → `raw_orders` (`block_upstream`).

### Live GPU Worktree Repair ([`examples/enterprise-repair-benchmark.json`](../examples/enterprise-repair-benchmark.json))
Evaluated live on an RTX 4070 inside `GitWorktreeSandbox` across all 6 enterprise cases (`5,000` orders, `73` dbt tests = `89` build nodes, unseen Month-2 holdout + incremental pass, `max_attempts=3`):

| Model | RCA | Verified repairs | Safe controls (false edits) | LLM calls (controls) | Tokens (in / out) | AST errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 3B` (Base) | 6 / 6 | **2 / 4** (`scd2_missing_current`, `mart_margin_unweighted`) | 2 / 2 (0) | 8 (0) | 4,481 / 1,656 | 2 (semicolons) |
| `Faultline 3B` (4-bit QLoRA+GRPO) | 6 / 6 | 1 / 4 (`scd2_missing_current` w/ `QUALIFY` in 51 tok vs 92) | 2 / 2 (0) | 10 (0) | 4,843 / 882 | **0** |

This benchmark explicitly surfaces the out-of-distribution transfer gap between the diagnosed single-model `eval_v2` contract (`13/14 = 92.9%`) and multi-model enterprise prompts—while confirming zero false edits and zero AST syntax violations on `Faultline 3B`.

```sh
faultline enterprise-repair --offline
```

---

## 21-Day Continuous Drift Monitor

Stateful prefix-only micro-batch KPI monitoring (`order_count`, `revenue_cents`, `paid_cents`, `refund_rate`; `seasonal_period=7`, weekend-aware median imputation on quarantined days) run live on an RTX 4070 with `Faultline 3B` at `5,000` orders/day ([`src/faultline/analysis/drift_monitor.py`](../src/faultline/analysis/drift_monitor.py), [`examples/drift-monitor-run.json`](../examples/drift-monitor-run.json)):

- **Detection**: **`2 / 2` true alerts** (Day 16 `paid_cents` spike $z = 27.81$; Day 19 `revenue_cents` spike $z = 26.30$) and **`0` false alerts** across all 19 quiet days.
- **Safety**: Day 16 (`int_payment_fanout`) localized `int_order_payments`, opened 1 worktree, ran 3 LLM attempts, failed `72/73` dbt checks, and safely `escalated` with **`0` false edits**. Day 19 (`upstream_pk_corruption`) localized `raw_orders` and returned `blocked_upstream` with **`0` LLM calls** and **`0` worktrees**.

```sh
faultline monitor --offline
```

---

## Property-Based Adversarial Holdout Fuzzer

Synthesizes 5 adversarial fixture classes from public schemas/ASTs without modifying frozen `benchmark_suite.py` ([`src/faultline/evaluation/fuzzer.py`](../src/faultline/evaluation/fuzzer.py), [`examples/holdout-fuzzer-report.json`](../examples/holdout-fuzzer-report.json)):

- **References**: **`46 / 46` accepted (`0.0%` false rejection rate)**.
- **Reward-hack mutants**: **`24 / 24` caught (`100.0%` catch rate)** across `unmatched_left_join` (`6/6`), `zero_denominator` (`4/4`), `null_propagation` (`4/4`), `retry_duplicates` (`5/5`), and `utc_boundary_shift` (`5/5`), catching `reward_dates` plus two additional static-suite bypasses (`late_arrivals_missing_coalesce_test`, `late_arrivals_inner_join`).

```sh
faultline fuzz --offline
```

---

## Blast Radius & Data FinOps

Symmetric multiset diffs, KPI deltas, and analytical BigQuery scan-cost estimates (`$6.25/TB` proxy; [`src/faultline/analysis/blast_radius.py`](../src/faultline/analysis/blast_radius.py), [`examples/blast-radius-report.json`](../examples/blast-radius-report.json)) across all 4 enterprise SQL faults at `5,000` orders (`2,807,127` full-warehouse scan bytes):

| Fault | Culprit model | Downstream corrected | Lateral regressions | Rows changed | Targeted backfill bytes | Scan savings vs. full rebuild |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `int_payment_fanout` | `int_order_payments` | 3 marts (`-$1,804,974.16` / `-60.37%` `paid_cents`) | **0** | 9,632 | 323,864 B | **88.46%** |
| `scd2_missing_current` | `int_customer_current` | 1 mart (`mart_customer_ltv`) | **0** | 500 | 94,000 B | **96.65%** |
| `incremental_watermark_drift` | `int_daily_incremental_events` | 1 mart (`mart_incremental_gmv`) | **0** | 1,131 | 453,528 B | **83.84%** |
| `mart_margin_unweighted` | `mart_margin_analytics` | 0 (leaf mart) | **0** | 6 | 184 B | **99.99%** |

```sh
faultline blast-radius --offline
```

---

## Mutation-Verified dbt Contract Synthesis

Synthesizes read-only dbt singular regression tests from before/after SQLGlot AST diffs and validates each test against 3 real `dbt` gates at `2,000` orders ([`src/faultline/repair/contracts.py`](../src/faultline/repair/contracts.py), [`examples/contract-synthesis-report.json`](../examples/contract-synthesis-report.json)) — **`4 / 4 (100%)` mutation-verified**:

| Fault | Synthesized contract pattern | Broken Month-1 failures | Fixed Month-1 | Unseen Month-2 holdout |
| --- | --- | ---: | ---: | ---: |
| `int_payment_fanout` | `join_removed_grain_preserved` | **1,429** (fail) | 0 (pass) | 0 (pass) |
| `scd2_missing_current` | `predicate_restored` | **100** (fail) | 0 (pass) | 0 (pass) |
| `incremental_watermark_drift` | `expression_changed` | **208** (fail) | 0 (pass) | 0 (pass) |
| `mart_margin_unweighted` | `aggregation_changed` | **3** (fail) | 0 (pass) | 0 (pass) |

```sh
faultline synthesize-tests --offline
```

---

## Iterative Multi-Layer Compound Repair

Orchestration benchmark using `oracle_callback` (measuring harness orchestration rather than LLM accuracy) at `2,000` orders (`12,698` raw rows, `73` dbt tests; [`src/faultline/repair/compound.py`](../src/faultline/repair/compound.py), [`examples/compound-repair-report.json`](../examples/compound-repair-report.json)) — **`4 / 4 (100%)` passed**:

| Compound Scenario | Repaired Models (1 Worktree) | Primary / Holdout / Incremental | Status |
| --- | --- | --- | --- |
| `int_payment_fanout` + `scd2_missing_current` | `int_customer_current`, `int_order_payments` | `73/73` · `73/73` · n/a | `review` (2-file PR) |
| `int_payment_fanout` + `mart_margin_unweighted` | `int_order_payments`, `mart_margin_analytics` | `73/73` · `73/73` · n/a | `review` (2-file PR) |
| `scd2_missing_current` + `incremental_watermark_drift` | `int_customer_current`, `int_daily_incremental_events` | `73/73` · `73/73` · pass | `review` (2-file PR) |
| `int_payment_fanout` + `upstream_pk_corruption` | none (`raw_orders` blocked) | `0` worktrees, `0` LLM calls, `0` edits | `blocked` |

```sh
faultline compound-repair --offline
```

---

## Reproducing All Publication Figures

All six deterministic publication SVGs (`docs/figures/fig1`–`fig6`) are generated directly from the recorded JSON artifacts:

```sh
faultline figures --out-dir docs/figures
```
