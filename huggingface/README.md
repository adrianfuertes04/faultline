---
language: [en]
license: apache-2.0
base_model: Qwen/Qwen2.5-Coder-3B-Instruct
library_name: peft
pipeline_tag: text-generation
tags: [sql, dbt, data-engineering, rlvr, grpo, qlora, lora, duckdb, faultline]
---

# Faultline-Coder-3B-QLoRA-GRPO

## Model summary

Faultline proposes a DuckDB query to repair a broken dbt metric or asks for clarification
when the contract is ambiguous. On the unseen `eval_v2` split, the system verified
**13 / 14 repairs (92.9%)** and made **0 / 6 false edits** on controls.

This repository contains a PEFT adapter. Training used a 4-bit NF4 quantized
[Qwen2.5-Coder-3B-Instruct](https://huggingface.co/Qwen/Qwen2.5-Coder-3B-Instruct)
base and drew examples strictly from the 44-scenario `train` split. A four-epoch
supervised fine-tuning (SFT) warm-start preceded two epochs of online GRPO with
groups of four, Schulman k3 KL regularization (β = 0.04) and deterministic DuckDB
execution rewards. The run used **3,370 MB peak VRAM** and took **1,235 s** on an
NVIDIA GeForce RTX 4070 Laptop GPU with 8 GB VRAM. The recorded values before
rounding are 3,370.4 MB and 1,235.4 s.

## Split protocol and failure analysis

The original domain-disjoint split reserves 44 scenarios for training and 20 for
testing. The training pipeline checks scenario membership and prompts. Reference
SQL and hidden fixtures stay out of inference prompts. A repair must match the
reference on both initial and hidden fixtures. Only initial verification feedback
can trigger a retry.

Analysis of `test` exposed two failure modes. The v1 1.5B DPO model had nine
end-of-sequence (EOS) or trailing-syntax failures. The 3B base escalated ten
repairable cases and proposed edits on two controls. The 3B QLoRA run replaced
the v1 unnormalized DPO objective with online execution feedback. On `test` it
recorded zero failures in all three categories, though two semantic mismatches remained.

Because `test` informed that diagnosis, the independent `eval_v2` split was created
afterward. Its five new domains were completely unseen during training and diagnosis.
The benchmark checks for overlap in scenario IDs, domains, model names and table
names, including hidden fixtures, against all 64 original scenarios. Repair families
can recur across domains.

## Evaluation

Both splits use the same frozen prompt and at most two attempts per repair.
Pass@1 counts first-attempt successes. Pass@k counts repairs verified within the
attempt budget. Wilson 95% confidence intervals apply to Pass@k. Each split has
14 repairs and six controls. Mean reward covers all 20 scenarios. The system
also checks upstream data and healthy models before asking the model for edits.
Full-precision results are in [the recorded evaluation summary](./rlvr-v2-summary.json).

### `test` · 20 scenarios across five domains

Domains include adtech spend, telecom call records, travel bookings, energy
metering and healthtech claims.

| Model | Pass@1 | Pass@k | Wilson 95% CI | False edits | Mean reward |
|---|---:|---:|---:|---:|---:|
| Qwen 0.5B | 7.1% | 1 / 14 (7.1%) | 1.3%–31.5% | 2 / 6 | 0.025 |
| Qwen 1.5B | 7.1% | 1 / 14 (7.1%) | 1.3%–31.5% | 2 / 6 | 0.025 |
| Qwen 3B | 28.6% | 4 / 14 (28.6%) | 11.7%–54.6% | 2 / 6 | 0.05 |
| Faultline 1.5B v1 DPO | 7.1% | 2 / 14 (14.3%) | 4.0%–39.9% | 0 / 6 | 0.1 |
| Faultline 1.5B v2 normalized DPO | 78.6% | 11 / 14 (78.6%) | 52.4%–92.4% | 2 / 6 | 0.61 |
| Faultline 1.5B v2 GRPO | 85.7% | 12 / 14 (85.7%) | 60.1%–96.0% | 0 / 6 | 0.85 |
| **Faultline 3B QLoRA + GRPO** | 85.7% | 12 / 14 (85.7%) | 60.1%–96.0% | 0 / 6 | 0.85 |

### `eval_v2` · 20 scenarios across five new domains

The new domains cover insurance policies, retail inventory, education courses,
freight customs and cloud metering.

| Model | Pass@1 | Pass@k | Wilson 95% CI | False edits | Mean reward |
|---|---:|---:|---:|---:|---:|
| Qwen 0.5B | 14.3% | 3 / 14 (21.4%) | 7.6%–47.6% | 2 / 6 | 0.075 |
| Qwen 1.5B | 0.0% | 0 / 14 (0.0%) | 0.0%–21.5% | 2 / 6 | -0.05 |
| Qwen 3B | 14.3% | 2 / 14 (14.3%) | 4.0%–39.9% | 2 / 6 | -0.065 |
| Faultline 1.5B v1 DPO | 7.1% | 2 / 14 (14.3%) | 4.0%–39.9% | 0 / 6 | 0.17 |
| Faultline 1.5B v2 normalized DPO | 71.4% | 10 / 14 (71.4%) | 45.4%–88.3% | 2 / 6 | 0.5 |
| Faultline 1.5B v2 GRPO | 85.7% | 12 / 14 (85.7%) | 60.1%–96.0% | 1 / 6 | 0.75 |
| **Faultline 3B QLoRA + GRPO** | 92.9% | 13 / 14 (92.9%) | 68.5%–98.7% | 0 / 6 | 0.96 |

### Paired comparison with the 3B base

Differences are adapter minus base. Paired bootstrap 95% intervals use 10,000
resamples. Pass@k differences are in percentage points (pp). Exact two-sided
McNemar tests compare verified repairs and, separately, correct outcomes across
all scenarios including controls. Displayed p-values are rounded to five decimals.

| Split | Δ Pass@k [95% CI], pp | Pass@k McNemar | Overall McNemar | Δ mean reward [95% CI] |
|---|---:|---:|---:|---:|
| `test` | +57.1 [+28.6, +85.7] | p = 0.00781 | p = 0.00195 | +0.8 [+0.45, +1.15] |
| `eval_v2` | +78.6 [+57.1, +100.0] | p = 0.00098 | p = 0.00024 | +1.025 [+0.705, +1.34] |

## Inference with PyTorch, PEFT and BitsAndBytes

Use a CUDA environment with PyTorch 2.5.1, Transformers 4.57.1, PEFT,
Accelerate and bitsandbytes. The example pins the base revision and uses greedy
decoding. Set `adapter` to a local staged directory to load the adapter offline
with a cached base. This example only prints the candidate.

```python
import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

base = "Qwen/Qwen2.5-Coder-3B-Instruct"
revision = "488639f1ff808d1d3d0ba301aef8c11461451ec5"
adapter = "adrianfuertes04/faultline-coder-3b-qlora-grpo"
dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
quant = BitsAndBytesConfig(
    load_in_4bit=True, bnb_4bit_quant_type="nf4",
    bnb_4bit_use_double_quant=True, bnb_4bit_compute_dtype=dtype,
)
tokenizer = AutoTokenizer.from_pretrained(base, revision=revision)
model = AutoModelForCausalLM.from_pretrained(
    base, revision=revision, quantization_config=quant, dtype=dtype, device_map={"": 0},
)
model = PeftModel.from_pretrained(model, adapter).eval()
messages = [
    {"role": "system", "content": (
        "Repair the metric according to its contract. Return one valid DuckDB SELECT "
        "statement (WITH is allowed) using the supplied tables and columns. Preserve "
        "the requested output names. Do not include markdown, comments or explanations. "
        "If the contract is ambiguous or underspecified and requires human clarification, "
        "return ESCALATE: <brief reason> instead of guessing."
    )},
    {"role": "user", "content": """Model: daily_rates
Contract: For each day, divide total clicks by total views as rate. Return NULL for zero views.
Tables:
events(day,clicks,views)
Current SQL:
SELECT day, AVG(clicks / views) AS rate FROM events GROUP BY day"""},
]
prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
with torch.inference_mode():
    tokens = model.generate(**inputs, max_new_tokens=220, do_sample=False,
                            pad_token_id=tokenizer.eos_token_id)
print(tokenizer.decode(tokens[0, inputs.input_ids.shape[1]:], skip_special_tokens=True))
```

## Intended use and limitations

Use this adapter for SQL repair research and review-assisted dbt development.
These small synthetic, domain-disjoint benchmarks share repair patterns. Their
confidence intervals are wide, and one proposed repair on `eval_v2` passed initial
checks but failed on hidden data. Zero observed false edits does not establish a
zero production error rate.

Treat generated SQL as untrusted. Validate the query and table allowlist, verify
results in an isolated sandbox on independent fixtures and require human pull
request review before deployment. Never use this adapter for unattended production
SQL deployment.

The Apache-2.0 metadata does not relicense the base weights. Review the
[Qwen Research License](https://huggingface.co/Qwen/Qwen2.5-Coder-3B-Instruct/blob/main/LICENSE)
before using or redistributing the base or derivatives.
