"""Collect train-only DuckDB preferences, then fit one LoRA adapter with SFT and DPO."""
import argparse
import importlib.util
import json
from pathlib import Path
import random
import re
import time

from benchmark_suite import (
    diagnose_scenario_duckdb, scenarios_by_split, validate_candidate_sql,
)
from eval_benchmark import (
    _generate, _score_action, _source_decision, build_repair_messages, load_model_with_adapter,
)
from models import LOCAL_MODELS, model_path


DEFAULT_OUTPUT = ".cache/adapters/faultline-coder-1.5b"


def _namespace(scenarios):
    return {name.casefold() for s in scenarios
            for name in (s.domain, s.model_name, *s.seeds, *s.holdout_seeds)}


def _train_inventory():
    train = scenarios_by_split("train")
    forbidden = _namespace(scenarios_by_split("test"))
    if any(s.split != "train" for s in train) or _namespace(train) & forbidden:
        raise ValueError("Train/test split violation in scenario, domain, model or table")
    return {s.id: s for s in train}, forbidden


def _validate_data(sft_examples, dpo_pairs):
    """Check persisted examples against the current split before loading any weights."""
    train, forbidden = _train_inventory()
    prompts = {}
    for rows, fields in ((sft_examples, ("completion",)), (dpo_pairs, ("chosen", "rejected"))):
        for row in rows:
            scenario = train.get(row.get("scenario_id"))
            if not scenario or row.get("split") != "train":
                raise ValueError("Training data must belong to the train split")
            if scenario.id not in prompts:
                prompts[scenario.id] = (build_repair_messages(scenario, []),
                                        build_repair_messages(scenario, diagnose_scenario_duckdb(scenario)))
            if row["messages"] not in prompts[scenario.id]:
                raise ValueError(f"Unexpected training prompt for {scenario.id}")
            for field in fields:
                names = re.findall(r"[a-z][a-z0-9_]*", row[field].casefold())
                if forbidden.intersection(names):
                    raise ValueError("Held-out identifier in training completion")


def collect_rlvr_data(generate_fn, *, samples_per_scenario=2, use_diagnosis=True):
    """Return (SFT examples, DPO pairs) sharing the exact same first-turn prompts."""
    train, _ = _train_inventory()
    if samples_per_scenario < 1:
        raise ValueError("samples_per_scenario must be positive")
    sft_examples, dpo_pairs = [], []
    for scenario in train.values():
        # Blocked and healthy controls never reach the policy at inference.
        if _source_decision(scenario):
            continue
        findings = diagnose_scenario_duckdb(scenario) if use_diagnosis else []
        messages = build_repair_messages(scenario, findings)
        base = dict(scenario_id=scenario.id, split=scenario.split, messages=messages)
        positive, negative = {}, {}

        def record(completion):
            reward = _score_action(scenario, completion)["reward"]
            bucket = positive if reward == 1.0 else negative
            bucket[completion] = reward
            return reward

        for _ in range(samples_per_scenario):
            record(_generate(generate_fn, messages)["raw"].strip())

        if scenario.category == "repair":
            target = validate_candidate_sql(scenario, scenario.reference_sql)
        elif scenario.category == "control_ambiguous":
            target = "ESCALATE: " + scenario.ambiguous_reason
        else:
            raise ValueError(f"Unexpected model decision for {scenario.id}")
        if record(target) != 1.0:
            raise ValueError(f"Unverified training target for {scenario.id}")

        # Include a realistic deterministic rejection even for perfect rollouts.
        record(validate_candidate_sql(scenario, scenario.source_sql))
        if scenario.category == "repair" and scenario.family == "join_fanout":
            record(scenario.source_sql.replace("sum(p.", "sum(distinct p.").strip())

        for chosen, reward in positive.items():
            sft_examples.append(dict(base, completion=chosen, reward=reward))
            for rejected, rejected_reward in negative.items():
                dpo_pairs.append(dict(base, chosen=chosen, rejected=rejected,
                                      chosen_reward=reward, rejected_reward=rejected_reward))
    _validate_data(sft_examples, dpo_pairs)
    return sft_examples, dpo_pairs


def compute_dpo_loss(policy_chosen_logps, policy_rejected_logps, ref_chosen_logps,
                     ref_rejected_logps, beta=0.1):
    """Mean negative log likelihood of the preferred response under DPO."""
    from torch.nn.functional import logsigmoid

    policy_margin = policy_chosen_logps - policy_rejected_logps
    reference_margin = ref_chosen_logps - ref_rejected_logps
    return -logsigmoid(beta * (policy_margin - reference_margin)).mean()


def _encode(tokenizer, messages, completion, device):
    import torch

    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    prefix = tokenizer.encode(prompt, add_special_tokens=False)
    suffix = tokenizer.encode(completion, add_special_tokens=False) + [tokenizer.eos_token_id]
    ids = torch.tensor([prefix + suffix], device=device)
    labels = ids.clone()
    labels[:, :len(prefix)] = -100
    return ids, labels


def _completion_logp(model, encoded):
    """Sum causal log probabilities of the response, including the end token."""
    from torch.nn.functional import cross_entropy

    ids, labels = encoded
    # One sequence per step. Project only the positions preceding assistant
    # tokens to Qwen's large vocabulary, especially with two live DPO graphs.
    positions = (labels[0, 1:] != -100).nonzero(as_tuple=True)[0]
    logits = model(input_ids=ids, logits_to_keep=positions).logits
    return -cross_entropy(logits[0].float(), labels[0, positions + 1], reduction="sum")


def train_lora_rlvr(sft_examples, dpo_pairs, *, model_key="qwen-1.5b", output_dir=DEFAULT_OUTPUT,
                    sft_epochs=2, dpo_epochs=1, lr=2e-4, dpo_lr=5e-5, lora_r=16,
                    lora_alpha=32, qlora=False):
    _validate_data(sft_examples, dpo_pairs)
    if min(sft_epochs, dpo_epochs) < 0 or not (sft_epochs or dpo_epochs):
        raise ValueError("Specify nonnegative epoch counts and at least one training phase")
    if (sft_epochs and not sft_examples) or (dpo_epochs and not dpo_pairs):
        raise ValueError("Missing data for a requested training phase")
    if qlora and importlib.util.find_spec("bitsandbytes") is None:
        raise RuntimeError("Install bitsandbytes to enable --qlora")

    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    start = time.perf_counter()
    torch.manual_seed(42)
    rng = random.Random(42)
    cuda = torch.cuda.is_available()
    if cuda:
        torch.cuda.reset_peak_memory_stats()
    dtype = torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else torch.float16
    folder = model_path(model_key)
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    options = dict(local_files_only=True, use_safetensors=True, dtype=dtype,
                   device_map={"": 0 if cuda else "cpu"})
    if qlora:
        options["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=dtype,
        )
    base = AutoModelForCausalLM.from_pretrained(folder, **options)
    base.config.use_cache = False
    if qlora:
        base = prepare_model_for_kbit_training(base, use_gradient_checkpointing=False)
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    config = LoraConfig(
        task_type="CAUSAL_LM", r=lora_r, lora_alpha=lora_alpha, bias="none", lora_dropout=0.0,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    )
    model = get_peft_model(base, config)
    model.train()
    params = [p for p in model.parameters() if p.requires_grad]

    def sft_loss(row):
        ids, labels = _encode(tokenizer, row["messages"], row["completion"], model.device)
        return model(input_ids=ids, labels=labels).loss

    def dpo_loss(row):
        chosen, rejected = [_encode(tokenizer, row["messages"], row[key], model.device)
                            for key in ("chosen", "rejected")]
        with torch.no_grad(), model.disable_adapter():
            ref_chosen = _completion_logp(model, chosen)
            ref_rejected = _completion_logp(model, rejected)
        return compute_dpo_loss(_completion_logp(model, chosen), _completion_logp(model, rejected),
                                ref_chosen, ref_rejected)

    def fit(rows, loss_fn, epochs, learning_rate):
        losses = []
        optimizer = torch.optim.AdamW(params, lr=learning_rate)
        for _ in range(epochs):
            for row in rng.sample(rows, len(rows)):
                optimizer.zero_grad(set_to_none=True)
                loss = loss_fn(row)
                if not torch.isfinite(loss):
                    raise FloatingPointError(f"Non-finite {loss_fn.__name__} for {row['scenario_id']}")
                loss.backward()
                torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
                optimizer.step()
                losses.append(loss.item())
        return losses

    sft_losses = fit(sft_examples, sft_loss, sft_epochs, lr)
    dpo_losses = fit(dpo_pairs, dpo_loss, dpo_epochs, dpo_lr)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(output)
    tokenizer.save_pretrained(output)
    report = dict(model_key=model_key, revision=LOCAL_MODELS[model_key].revision,
                  sft_losses=sft_losses, dpo_losses=dpo_losses, train_examples=len(sft_examples),
                  dpo_pairs=len(dpo_pairs), elapsed_s=round(time.perf_counter() - start, 3),
                  vram_peak_mb=torch.cuda.max_memory_allocated() / 2**20 if cuda else 0,
                  split_verified="train_only", qlora=qlora, sft_epochs=sft_epochs, dpo_epochs=dpo_epochs)
    (output / "training_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--model", choices=LOCAL_MODELS, default="qwen-1.5b")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT))
    parser.add_argument("--samples-per-scenario", type=int, default=2)
    parser.add_argument("--sft-epochs", type=int, default=2)
    parser.add_argument("--dpo-epochs", type=int, default=1)
    parser.add_argument("--qlora", action="store_true")
    args = parser.parse_args()
    if not (args.collect or args.train):
        parser.error("Choose --collect, --train, or both")
    data_file = args.output / "rlvr_data.json"
    if args.collect:
        _train_inventory()
        generate, meta, cleanup = load_model_with_adapter(args.model, sample=True)
        try:
            sft, pairs = collect_rlvr_data(generate, samples_per_scenario=args.samples_per_scenario)
        finally:
            cleanup()
        data = dict(model=meta, sft_examples=sft, dpo_pairs=pairs)
        args.output.mkdir(parents=True, exist_ok=True)
        data_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"Collected {len(sft)} examples and {len(pairs)} preferences in {data_file}")
    elif args.train:
        if not data_file.exists():
            parser.error(f"Run --collect first to create {data_file}")
        data = json.loads(data_file.read_text(encoding="utf-8"))
    if args.train:
        report = train_lora_rlvr(data["sft_examples"], data["dpo_pairs"], model_key=args.model,
                                 output_dir=args.output, sft_epochs=args.sft_epochs,
                                 dpo_epochs=args.dpo_epochs, qlora=args.qlora)
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
