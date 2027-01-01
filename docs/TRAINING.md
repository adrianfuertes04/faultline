# RLVR v2 Post-Training (`Faultline-Coder` 1.5B & 3B)

Faultline post-trains small local Qwen2.5-Coder checkpoints (`1.5B` bf16 LoRA and `3B` 4-bit NF4 QLoRA) on a consumer **NVIDIA GeForce RTX 4070 Laptop GPU (8 GB VRAM)** using Reinforcement Learning with Verifiable Rewards (RLVR) backed by deterministic DuckDB execution and holdout verification.

![RLVR v2 Pass@k progression across frozen test and unseen eval_v2 splits](figures/fig1-rlvr-v2-progression.svg)

## 1. Forensic Diagnosis of RLVR v1

Evaluating RLVR v1 (`Faultline-Coder-1.5B`, unnormalized-sum DPO) and base checkpoints on the 20-scenario `test` split exposed two distinct failure mechanisms:

1. **EOS / trailing-syntax degeneration in v1 DPO (`9 / 12` missed repairs)**: unnormalized token-sum DPO (`reduction="sum"`) after 3 epochs of batch-size-1 SFT distorted length likelihoods, causing the model to emit the correct SQL query and then append trailing garbage tokens or fail to terminate cleanly.
2. **Over-escalation and control false edits in Base `3B`**: `Qwen2.5-Coder 3B` (Base) over-escalated `10 / 14` repairable `test` cases (`11 / 14` on `eval_v2`) while making `2 / 6` false edits on negative controls (`ambiguous_abstention_rate = 0.0`).

## 2. Strict Train-Only Split & Zero-Leakage Guarantee

All RLVR v2 training runs draw exclusively from the **44-scenario `train` split** (`benchmark_suite.py`; `split_verified: "train_only"` in [`examples/rlvr-v2-summary.json`](../examples/rlvr-v2-summary.json)). Neither `test` nor `eval_v2` is ever touched during SFT warm-start, preference generation, or online GRPO rollouts.

Because `test` informed the v1 failure diagnosis, an independent post-diagnosis evaluation split (**`eval_v2`**, [`src/faultline/evaluation/eval_v2.py`](../src/faultline/evaluation/eval_v2.py)) was authored afterward across 5 completely new domains (`insurance_policies`, `retail_inventory`, `edtech_courses`, `freight_customs`, `cloud_metering`). `verify_zero_leakage()` programmatically guarantees zero overlap in scenario IDs, domains, model names, base tables, and holdout tables against all 64 original scenarios (verified by [`tests/test_eval_v2_stats.py`](../tests/test_eval_v2_stats.py)).

## 3. RLVR v2 Training Recipes

Implemented in [`src/faultline/training/rlvr.py`](../src/faultline/training/rlvr.py):

- **Length-normalized DPO v2 + SFT anchor (`1.5B` bf16 LoRA)**: replaces token-sum log-probabilities with length-normalized log-probabilities plus an SFT anchor term (`2` SFT epochs + `1` DPO epoch; `3,737.7 MB` peak VRAM, `241.2 s`). Eliminated 100% of EOS / trailing-syntax failures (`9 → 0` on `test`, `6 → 0` on `eval_v2`).
- **Online Batched GRPO + Schulman $k_3$ KL (`1.5B` bf16 LoRA)**: `4` SFT warm-start epochs (`sft_last_loss = 0.0013`) followed by `2` epochs of online GRPO (`group_size = 4`, temperature `0.7`, KL $\beta = 0.04$, `grpo_mean_kl = 0.1493`, `3,471.0 MB` peak VRAM, `710.8 s`) scored directly by the deterministic DuckDB verifier (`+1.0` verified repair / abstention, `+0.2` initial-only, `-0.5` broken SQL, `-1.0` control false edit).
- **4-bit NF4 QLoRA + Online GRPO (`3B`)**: double-quantized 4-bit NF4 `Qwen/Qwen2.5-Coder-3B-Instruct` (`bf16` compute) with `4` SFT epochs (`sft_last_loss = 0.0010`) + `2` online GRPO epochs (`group_size = 4`, KL $\beta = 0.04$, `grpo_mean_kl = 0.1553`). Fits in **`3,370.4 MB` peak VRAM**—less memory than `1.5B` bf16 LoRA—and finishes in **`1,235.4 s`** on an 8 GB consumer laptop GPU.

## 4. Evaluation Results (`test` & Unseen `eval_v2`)

All 7 checkpoints were evaluated under the exact same frozen prompt and `max_attempts = 2` budget ([`examples/rlvr-v2-summary.json`](../examples/rlvr-v2-summary.json)):

| Model & recipe (strictly `train`-only) | `test` Pass@k (Wilson 95% CI) | `test` False edits | `eval_v2` Pass@k (Wilson 95% CI) | `eval_v2` False edits | `eval_v2` Mean reward | Peak VRAM / Time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `Qwen2.5-Coder 0.5B` (Base) | 1 / 14 · 7.1% (`1.3–31.5%`) | 2 / 6 (33.3%) | 3 / 14 · 21.4% (`7.6–47.6%`) | 2 / 6 (33.3%) | +0.075 | — |
| `Qwen2.5-Coder 1.5B` (Base) | 1 / 14 · 7.1% (`1.3–31.5%`) | 2 / 6 (33.3%) | 0 / 14 · 0.0% (`0.0–21.5%`) | 2 / 6 (33.3%) | -0.050 | — |
| `Qwen2.5-Coder 3B` (Base) | 4 / 14 · 28.6% (`11.7–54.6%`) | 2 / 6 (33.3%) | 2 / 14 · 14.3% (`4.0–39.9%`) | 2 / 6 (33.3%) | -0.065 | — |
| `Faultline 1.5B` · RLVR v1 (DPO unnorm.) | 2 / 14 · 14.3% (`4.0–39.9%`) | 0 / 6 (0.0%) | 2 / 14 · 14.3% (`4.0–39.9%`) | 0 / 6 (0.0%) | +0.170 | 3,848 MB / 184 s |
| `Faultline 1.5B` · RLVR v2 (DPO len-norm) | 11 / 14 · 78.6% (`52.4–92.4%`) | 2 / 6 (33.3%) | 10 / 14 · 71.4% (`45.4–88.3%`) | 2 / 6 (33.3%) | +0.500 | 3,738 MB / 241 s |
| [**`Faultline 1.5B` · RLVR v2 (Online GRPO)**](../examples/rlvr-evalv2-grpo-1.5b.json) | **12 / 14 · 85.7%** (`60.1–96.0%`) | **0 / 6 (0.0%)** | **12 / 14 · 85.7%** (`60.1–96.0%`) | 1 / 6 (16.7%) | +0.750 | 3,471 MB / 711 s |
| [**`Faultline 3B` · 4-bit QLoRA + Online GRPO**](../examples/rlvr-evalv2-qlora-grpo-3b.json) | **12 / 14 · 85.7%** (`60.1–96.0%`) | **0 / 6 (0.0%)** | **13 / 14 · 92.9%** (`68.5–98.7%`) | **0 / 6 (0.0%)** | **+0.960** | **3,370 MB / 1,235 s** |

## 5. Paired Statistical Significance

Computed via [`src/faultline/evaluation/stats.py`](../src/faultline/evaluation/stats.py) using **10,000-resample paired bootstrap 95% confidence intervals** and **exact two-sided McNemar tests**:

| Comparison | Split | $\Delta\text{Pass@k}$ [95% CI] | Pass@k McNemar $p$ | Overall (20-scen.) McNemar $p$ | $\Delta$ Mean reward [95% CI] |
| --- | --- | ---: | ---: | ---: | ---: |
| `Base 3B → Faultline 3B (QLoRA+GRPO)` | `eval_v2` | **+78.6 pp** `[+57.1, +100.0]` | **`0.00098`** | **`0.00024`** | **+1.025** `[+0.705, +1.340]` |
| `Base 3B → Faultline 3B (QLoRA+GRPO)` | `test` | **+57.1 pp** `[+28.6, +85.7]` | **`0.00781`** | **`0.00195`** | **+0.800** `[+0.450, +1.150]` |
| `Base 1.5B → Faultline 1.5B (GRPO)` | `eval_v2` | **+85.7 pp** `[+64.3, +100.0]` | **`0.00049`** | **`0.00342`** | **+0.800** `[+0.350, +1.200]` |
| `Base 1.5B → Faultline 1.5B (GRPO)` | `test` | **+78.6 pp** `[+57.1, +100.0]` | **`0.00098`** | **`0.00098`** | **+0.825** `[+0.525, +1.125]` |
| `v1 DPO 1.5B → Faultline 1.5B (GRPO)` | `test` | **+71.4 pp** `[+50.0, +92.9]` | **`0.00195`** | **`0.00195`** | **+0.750** `[+0.450, +1.050]` |

## 6. Reproduction & Frontier Ceiling Evaluation

Install training dependencies (`requirements/train.txt`) and reproduce training, local evaluation, remote OpenAI-compatible ceiling evaluation, or statistical comparison under the exact same frozen prompt and verifier:

```sh
python -m pip install -r requirements/train.txt

# 1. Train 3B 4-bit QLoRA + Online GRPO strictly on train split
python -m faultline.training.rlvr --algo grpo --train --model qwen-3b --qlora \
  --sft-epochs 4 --grpo-epochs 2 --group-size 4 --temperatures 0.7

# 2. Evaluate trained adapter on unseen eval_v2 split
python -m faultline.evaluation.runner --split eval_v2 --model qwen-3b --qlora \
  --adapter .cache/adapters/faultline-coder-3b-qlora-grpo

# 3. Benchmark pinned 7B local checkpoint or any OpenAI-compatible API ceiling
python -m faultline.evaluation.runner --split eval_v2 --openai-model gpt-4o --out runs/frontier-evalv2.json

# 4. Run paired bootstrap & exact McNemar significance tests
python -m faultline.evaluation.stats --compare examples/rlvr-evalv2-3b.json examples/rlvr-evalv2-qlora-grpo-3b.json
```

## 7. Hugging Face Hub Model Card & Safe Publishing

The [`huggingface/README.md`](../huggingface/README.md) model card documents `Faultline-Coder-3B-QLoRA-GRPO` with complete evaluation tables, PyTorch/PEFT/BitsAndBytes inference code, and intended-use safety guardrails. [`src/faultline/training/publish_hf.py`](../src/faultline/training/publish_hf.py) stages the adapter and scans all artifacts for local path leaks (`--dry-run` is enabled by default):

```sh
python -m faultline.training.publish_hf --dry-run
```
