"""Train LoRA adapters with DuckDB-verified preferences or online GRPO."""
import argparse
from functools import partial
import importlib.util
import inspect
import json
import math
from pathlib import Path
import random
import re
import time

from faultline.evaluation.benchmark_suite import (
    diagnose_scenario_duckdb, scenarios_by_split, validate_candidate_sql,
)
from faultline.evaluation.runner import (
    _decoding_options, _generate, _scenarios_for_split, _score_action, _source_decision,
    build_repair_messages, load_model_with_adapter,
)
from faultline.models import LOCAL_MODELS, _check_qlora, _load_checkpoint
from faultline.paths import REPO_ROOT


DEFAULT_OUTPUT = REPO_ROOT / ".cache/adapters/faultline-coder-1.5b"


def _namespace(scenarios):
    return {name.casefold() for s in scenarios
            for name in (s.id, s.domain, s.model_name, *s.seeds, *s.holdout_seeds)}


def _train_inventory():
    train = scenarios_by_split("train")
    forbidden = _namespace(scenarios_by_split("test"))
    if importlib.util.find_spec("faultline.evaluation.eval_v2") is not None:
        forbidden.update(_namespace(_scenarios_for_split("eval_v2")))
    if any(s.split != "train" for s in train) or _namespace(train) & forbidden:
        raise ValueError("Train/test split violation in scenario, domain, model or table")
    return {s.id: s for s in train}, forbidden


def _check_identifiers(text, forbidden):
    if forbidden.intersection(re.findall(r"[a-z][a-z0-9_]*", text.casefold())):
        raise ValueError("Held-out identifier in training completion")


def _validate_data(sft_examples, dpo_pairs):
    """Check persisted examples against the current split before loading any weights."""
    train, forbidden = _train_inventory()
    prompts = {}
    for rows, fields in ((sft_examples, ("completion",)), (dpo_pairs, ("chosen", "rejected"))):
        for row in rows:
            scenario = train.get(row.get("scenario_id"))
            if (not scenario or row.get("split") != "train"
                    or scenario.category not in ("repair", "control_ambiguous")):
                raise ValueError("Training data must belong to the train split")
            if scenario.id not in prompts:
                prompts[scenario.id] = (build_repair_messages(scenario, []),
                                        build_repair_messages(scenario, diagnose_scenario_duckdb(scenario)))
            if row["messages"] not in prompts[scenario.id]:
                raise ValueError(f"Unexpected training prompt for {scenario.id}")
            for field in fields:
                _check_identifiers(row[field], forbidden)


def _verified_target(scenario):
    if scenario.category == "repair":
        target = validate_candidate_sql(scenario, scenario.reference_sql)
    elif scenario.category == "control_ambiguous":
        target = "ESCALATE: " + scenario.ambiguous_reason
    else:
        raise ValueError(f"Unexpected model decision for {scenario.id}")
    if _score_action(scenario, target)["reward"] != 1.0:
        raise ValueError(f"Unverified training target for {scenario.id}")
    return target


def _temperatures(values):
    values = tuple(float(t) for t in values)
    if not values or any(t < 0 or not math.isfinite(t) for t in values):
        raise ValueError("Provide at least one finite, nonnegative temperature")
    return values


def _diverse_pairs(positive, negative, source, limit):
    # Cover each reward tier, then the original bug, before repeating negatives.
    first = {}
    for text, reward in negative.items():
        first.setdefault(reward, text)
    ranked = list(dict.fromkeys([*first.values(), source, *negative]))
    choices = list(positive)
    for offset in range(len(choices)):
        for index, text in enumerate(ranked):
            if not limit:
                return
            if text in negative:
                yield choices[(index + offset) % len(choices)], text
                limit -= 1


def collect_rlvr_data(generate_fn, *, samples_per_scenario=2, use_diagnosis=True,
                      temperatures=None, max_pairs_per_scenario=None):
    """Return (SFT examples, DPO pairs) sharing the exact same first-turn prompts."""
    train, _ = _train_inventory()
    if samples_per_scenario < 1:
        raise ValueError("samples_per_scenario must be positive")
    if max_pairs_per_scenario is not None and max_pairs_per_scenario < 1:
        raise ValueError("max_pairs_per_scenario must be positive")
    if temperatures is not None:
        temperatures = _temperatures(temperatures)
        try:
            inspect.signature(generate_fn).bind([], temperature=temperatures[0])
        except (TypeError, ValueError):
            # Legacy message-only generators. Do not mask errors inside a generator.
            temperatures = None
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

        for i in range(samples_per_scenario):
            generate = (partial(generate_fn, temperature=temperatures[i % len(temperatures)])
                        if temperatures else generate_fn)
            record(_generate(generate, messages)["raw"].strip())

        positive[_verified_target(scenario)] = 1.0

        # Include a realistic deterministic rejection even for perfect rollouts.
        source = validate_candidate_sql(scenario, scenario.source_sql)
        record(source)
        if scenario.category == "repair" and scenario.family == "join_fanout":
            record(scenario.source_sql.replace("sum(p.", "sum(distinct p.").strip())

        for chosen, reward in positive.items():
            sft_examples.append(dict(base, completion=chosen, reward=reward))
        pairs = ((c, r) for c in positive for r in negative)
        if max_pairs_per_scenario is not None:
            pairs = _diverse_pairs(positive, negative, source, max_pairs_per_scenario)
        for chosen, rejected in pairs:
            dpo_pairs.append(dict(base, chosen=chosen, rejected=rejected,
                                  chosen_reward=positive[chosen], rejected_reward=negative[rejected]))
    _validate_data(sft_examples, dpo_pairs)
    return sft_examples, dpo_pairs


def compute_dpo_loss(policy_chosen_logps, policy_rejected_logps, ref_chosen_logps,
                     ref_rejected_logps, beta=0.1, sft_chosen_nll=None, sft_weight=0.0):
    """Mean negative log likelihood of the preferred response under DPO."""
    from torch.nn.functional import logsigmoid

    policy_margin = policy_chosen_logps - policy_rejected_logps
    reference_margin = ref_chosen_logps - ref_rejected_logps
    loss = -logsigmoid(beta * (policy_margin - reference_margin)).mean()
    if sft_chosen_nll is not None and sft_weight > 0:
        loss = loss + sft_weight * sft_chosen_nll
    return loss


def compute_group_advantages(rewards, eps=1e-6):
    if len(rewards) < 2:
        return [0.0] * len(rewards)
    mean = sum(rewards) / len(rewards)
    std = math.sqrt(sum((r - mean) ** 2 for r in rewards) / len(rewards))
    if std < eps:
        return [0.0] * len(rewards)
    return [(r - mean) / (std + eps) for r in rewards]


def compute_kl_k3(policy_token_logps, ref_token_logps):
    """Per-token Schulman k3 estimator. expm1 preserves precision near zero."""
    import torch

    delta = torch.clamp(ref_token_logps - policy_token_logps, -10.0, 10.0)
    return torch.expm1(delta) - delta


def compute_grpo_loss(policy_token_logps, old_token_logps, ref_token_logps, advantage,
                      *, clip_eps=0.2, kl_beta=0.04):
    import torch

    ratio = torch.exp(torch.clamp(policy_token_logps - old_token_logps, -10.0, 10.0))
    clipped = torch.clamp(ratio, 1.0 - clip_eps, 1.0 + clip_eps)
    surrogate = torch.minimum(ratio * advantage, clipped * advantage)
    return -(surrogate - kl_beta * compute_kl_k3(policy_token_logps, ref_token_logps)).mean()


def _encode(tokenizer, messages, completion, device):
    import torch

    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    prefix = tokenizer.encode(prompt, add_special_tokens=False)
    suffix = tokenizer.encode(completion, add_special_tokens=False) + [tokenizer.eos_token_id]
    return _encoded_ids(torch.tensor([prefix + suffix], device=device), len(prefix))


def _encoded_ids(ids, prompt_len):
    labels = ids.clone()
    labels[:, :prompt_len] = -100
    return ids, labels


def _completion_token_logps(model, encoded):
    """Causal log probabilities of each response token, including EOS."""
    from torch.nn.functional import cross_entropy

    ids, labels = encoded
    # One sequence per step. Project only the positions preceding assistant
    # tokens to Qwen's large vocabulary, especially with two live DPO graphs.
    positions = (labels[0, 1:] != -100).nonzero(as_tuple=True)[0]
    logits = model(input_ids=ids, logits_to_keep=positions).logits
    return -cross_entropy(logits[0].float(), labels[0, positions + 1], reduction="none")


def _completion_logp(model, encoded, *, normalize=False):
    tokens = _completion_token_logps(model, encoded)
    return tokens.mean() if normalize else tokens.sum()


def _load_policy(model_key, qlora, lora_r, lora_alpha, lora_dropout, seed, init_adapter=None):
    import torch

    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
    base, tokenizer, _ = _load_checkpoint(model_key, training=True, qlora=qlora)
    from peft import LoraConfig, PeftModel, get_peft_model, prepare_model_for_kbit_training

    base.config.use_cache = False
    if qlora:
        base = prepare_model_for_kbit_training(base, use_gradient_checkpointing=False)
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    if init_adapter is not None:
        model = PeftModel.from_pretrained(base, str(init_adapter), is_trainable=True, local_files_only=True)
    else:
        config = LoraConfig(
            task_type="CAUSAL_LM", r=lora_r, lora_alpha=lora_alpha, bias="none", lora_dropout=lora_dropout,
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
        )
        model = get_peft_model(base, config)
    model.train()
    return model, tokenizer, [p for p in model.parameters() if p.requires_grad]


def _step(optimizer, params, scheduler=None, scale=1.0):
    import torch

    if scale != 1.0:
        for param in params:
            if param.grad is not None:
                param.grad.mul_(scale)
    torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
    optimizer.step()
    if scheduler is not None:
        scheduler.step()
    optimizer.zero_grad(set_to_none=True)


def _fit(rows, loss_fn, params, rng, epochs, lr, grad_accum, cosine_schedule):
    import torch

    if not epochs:
        return []
    optimizer = torch.optim.AdamW(params, lr=lr)
    optimizer.zero_grad(set_to_none=True)
    scheduler = None
    if cosine_schedule:
        steps = epochs * math.ceil(len(rows) / grad_accum)
        warmup = math.ceil(steps * 0.1)

        def factor(step):
            if step < warmup:
                return (step + 1) / warmup
            return 0.5 * (1 + math.cos(math.pi * (step - warmup + 1) / (steps - warmup + 1)))

        scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, factor)
    losses = []
    for _ in range(epochs):
        shuffled = rng.sample(rows, len(rows))
        for i in range(0, len(rows), grad_accum):
            batch = shuffled[i:i + grad_accum]
            for row in batch:
                loss = loss_fn(row)
                if not torch.isfinite(loss):
                    raise FloatingPointError(f"Non-finite training loss for {row['scenario_id']}")
                (loss / len(batch)).backward()
                losses.append(loss.item())
            _step(optimizer, params, scheduler)
    return losses


def _sft_loss(row, *, model, tokenizer):
    encoded = _encode(tokenizer, row["messages"], row["completion"], model.device)
    return -_completion_logp(model, encoded, normalize=True)


def _save_training(model, tokenizer, output_dir, start, model_key, **metrics):
    import torch

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(output)
    tokenizer.save_pretrained(output)
    if metrics.get("init_adapter") is not None:
        # PEFT restores these settings from the adapter, ignoring fresh LoRA defaults.
        config = model.peft_config["default"]
        metrics.update(lora_r=config.r, lora_alpha=config.lora_alpha, lora_dropout=config.lora_dropout)
    report = dict(model_key=model_key, revision=LOCAL_MODELS[model_key].revision,
                  elapsed_s=round(time.perf_counter() - start, 3),
                  vram_peak_mb=torch.cuda.max_memory_allocated() / 2**20 if torch.cuda.is_available() else 0,
                  split_verified="train_only", **metrics)
    (output / "training_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def train_lora_rlvr(sft_examples, dpo_pairs, *, model_key="qwen-1.5b", output_dir=DEFAULT_OUTPUT,
                    sft_epochs=2, dpo_epochs=1, lr=2e-4, dpo_lr=5e-5, lora_r=16,
                    lora_alpha=32, qlora=False, length_norm=False, dpo_sft_weight=0.0,
                    grad_accum=1, lora_dropout=0.0, beta=0.1, cosine_schedule=False):
    _validate_data(sft_examples, dpo_pairs)
    if min(sft_epochs, dpo_epochs) < 0 or not (sft_epochs or dpo_epochs):
        raise ValueError("Specify nonnegative epoch counts and at least one training phase")
    if (sft_epochs and not sft_examples) or (dpo_epochs and not dpo_pairs):
        raise ValueError("Missing data for a requested training phase")
    if grad_accum < 1 or dpo_sft_weight < 0 or beta <= 0:
        raise ValueError("Require positive grad_accum and beta, and nonnegative dpo_sft_weight")
    _check_qlora(qlora)

    import torch

    start = time.perf_counter()
    rng = random.Random(42)
    model, tokenizer, params = _load_policy(model_key, qlora, lora_r, lora_alpha, lora_dropout, 42)

    def dpo_loss(row):
        chosen, rejected = [_encode(tokenizer, row["messages"], row[key], model.device)
                            for key in ("chosen", "rejected")]
        with torch.no_grad(), model.disable_adapter():
            ref_chosen = _completion_logp(model, chosen, normalize=length_norm)
            ref_rejected = _completion_logp(model, rejected, normalize=length_norm)
        chosen_tokens = _completion_token_logps(model, chosen)
        return compute_dpo_loss(
            chosen_tokens.mean() if length_norm else chosen_tokens.sum(),
            _completion_logp(model, rejected, normalize=length_norm), ref_chosen, ref_rejected,
            beta=beta, sft_chosen_nll=-chosen_tokens.mean(), sft_weight=dpo_sft_weight,
        )

    sft_loss = partial(_sft_loss, model=model, tokenizer=tokenizer)
    sft_losses = _fit(sft_examples, sft_loss, params, rng, sft_epochs, lr, grad_accum, cosine_schedule)
    dpo_losses = _fit(dpo_pairs, dpo_loss, params, rng, dpo_epochs, dpo_lr, grad_accum, cosine_schedule)
    return _save_training(
        model, tokenizer, output_dir, start, model_key, algorithm="sft_dpo", seed=42,
        sft_losses=sft_losses, dpo_losses=dpo_losses, train_examples=len(sft_examples),
        dpo_pairs=len(dpo_pairs), qlora=qlora, sft_epochs=sft_epochs, dpo_epochs=dpo_epochs,
        lr=lr, dpo_lr=dpo_lr, lora_r=lora_r, lora_alpha=lora_alpha, lora_dropout=lora_dropout,
        length_norm=length_norm, dpo_sft_weight=dpo_sft_weight, grad_accum=grad_accum,
        beta=beta, cosine_schedule=cosine_schedule,
    )


def _set_cache_and_gc(model, *, use_cache: bool):
    """Toggle KV cache & gradient checkpointing on both PEFT wrapper and underlying base model."""
    if use_cache and hasattr(model, "gradient_checkpointing_disable"):
        model.gradient_checkpointing_disable()
    targets = [model]
    base = getattr(getattr(model, "base_model", None), "model", None)
    if base is not None:
        targets.append(base)
    for target in targets:
        cfg = getattr(target, "config", None)
        if cfg is not None and hasattr(cfg, "use_cache"):
            cfg.use_cache = use_cache
    if not use_cache and hasattr(model, "gradient_checkpointing_enable"):
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})


def _trim_after_eos(seq, prompt_len, eos_id):
    """Trim padding after the first EOS token in a generated 1-D sequence tensor."""
    if eos_id is None:
        return seq.unsqueeze(0)
    tail = seq[prompt_len:]
    hits = (tail == eos_id).nonzero(as_tuple=True)[0]
    if len(hits):
        end = prompt_len + int(hits[0].item()) + 1
        return seq[:end].unsqueeze(0)
    return seq.unsqueeze(0)


def _sample_group(model, tokenizer, scenario, messages, temperatures, group_size, max_new_tokens,
                  forbidden):
    import torch

    prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    prefix = tokenizer.encode(prompt, add_special_tokens=False)
    ids = torch.tensor([prefix], device=model.device)
    group, rewards = [], []
    if len(set(temperatures)) == 1 and group_size > 1:
        options = _decoding_options(True, temperatures[0])
        outputs = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=True,
                                 max_new_tokens=max_new_tokens, num_return_sequences=group_size,
                                 pad_token_id=tokenizer.eos_token_id, **options)
        for row_idx in range(outputs.shape[0]):
            trimmed = _trim_after_eos(outputs[row_idx], len(prefix), tokenizer.eos_token_id)
            raw = tokenizer.decode(trimmed[0, len(prefix):], skip_special_tokens=True)
            reward = _score_action(scenario, raw)["reward"]
            _check_identifiers(raw, forbidden)
            group.append(_encoded_ids(trimmed, len(prefix)))
            rewards.append(reward)
        return group, rewards

    for i in range(group_size):
        options = _decoding_options(True, temperatures[i % len(temperatures)])
        output = model.generate(input_ids=ids, attention_mask=torch.ones_like(ids), use_cache=True,
                                max_new_tokens=max_new_tokens, pad_token_id=tokenizer.eos_token_id,
                                **options)
        raw = tokenizer.decode(output[0, len(prefix):], skip_special_tokens=True)
        reward = _score_action(scenario, raw)["reward"]
        _check_identifiers(raw, forbidden)
        # Keep the actual sampled IDs, including EOS. Decoding and re-encoding
        # can merge tokens and assign likelihood to a different trajectory.
        group.append(_encoded_ids(output, len(prefix)))
        rewards.append(reward)
    return group, rewards


def _grpo_group(model, tokenizer, scenario, row, forbidden, *, group_size, temperatures,
                max_new_tokens, grad_accum, clip_eps, kl_beta):
    import torch

    model.eval()
    _set_cache_and_gc(model, use_cache=True)
    try:
        with torch.no_grad():
            group, rewards = _sample_group(model, tokenizer, scenario, row["messages"],
                                           temperatures, group_size, max_new_tokens, forbidden)
            # Report only unaided rollouts, even if a target is injected for training.
            verified = rewards.count(1.0) / group_size
            mean_reward = sum(rewards) / group_size
            if verified == 1.0:
                return 0.0, mean_reward, 0.0, verified, False
            if len(set(rewards)) == 1:
                group[-1] = _encode(tokenizer, row["messages"], row["completion"], model.device)
                rewards[-1] = 1.0
            advantages = compute_group_advantages(rewards)
            _set_cache_and_gc(model, use_cache=False)
            old = [_completion_token_logps(model, encoded) for encoded in group]
            with model.disable_adapter():
                ref = [_completion_token_logps(model, encoded) for encoded in group]
    finally:
        _set_cache_and_gc(model, use_cache=False)
        model.train()

    # Match the dropout-free rollout policy while retaining gradient checkpointing.
    for module in model.modules():
        if isinstance(module, torch.nn.Dropout):
            module.eval()
    loss_total = kl_total = 0.0
    for encoded, previous, reference, advantage in zip(group, old, ref, advantages, strict=True):
        policy = _completion_token_logps(model, encoded)
        loss = compute_grpo_loss(policy, previous, reference, advantage, clip_eps=clip_eps, kl_beta=kl_beta)
        if not torch.isfinite(loss):
            raise FloatingPointError(f"Non-finite GRPO loss for {scenario.id}")
        (loss / (len(group) * grad_accum)).backward()
        loss_total += loss.item()
        kl_total += compute_kl_k3(policy.detach(), reference).mean().item()
    return loss_total / group_size, mean_reward, kl_total / group_size, verified, True


def train_grpo_rlvr(*, model_key="qwen-1.5b", output_dir=DEFAULT_OUTPUT, init_adapter=None,
                    sft_epochs=2, grpo_epochs=2, group_size=4, temperatures=(0.4, 0.7, 0.9),
                    lr=1e-4, grpo_lr=2e-5, kl_beta=0.04, clip_eps=0.2, grad_accum=4,
                    lora_r=16, lora_alpha=32, lora_dropout=0.05, qlora=False,
                    max_new_tokens=220, seed=42):
    train, forbidden = _train_inventory()
    if sft_epochs < 0 or grpo_epochs < 1 or group_size < 2 or grad_accum < 1 or max_new_tokens < 1:
        raise ValueError("Invalid epochs, group_size, grad_accum or max_new_tokens for GRPO")
    if kl_beta < 0 or not 0 < clip_eps < 1:
        raise ValueError("Require kl_beta >= 0 and 0 < clip_eps < 1")
    temperatures = _temperatures(temperatures)
    _check_qlora(qlora)
    start = time.perf_counter()
    rows = []
    for scenario in train.values():
        if scenario.category not in ("repair", "control_ambiguous") or _source_decision(scenario):
            continue
        messages = build_repair_messages(scenario, diagnose_scenario_duckdb(scenario))
        target = _verified_target(scenario)
        _check_identifiers(target, forbidden)
        rows.append(dict(scenario_id=scenario.id, messages=messages, completion=target))
    if not rows:
        raise ValueError("No train scenarios reach the policy")

    import torch

    rng = random.Random(seed)
    model, tokenizer, params = _load_policy(model_key, qlora, lora_r, lora_alpha, lora_dropout,
                                            seed, init_adapter)
    sft_loss = partial(_sft_loss, model=model, tokenizer=tokenizer)
    sft_losses = _fit(rows, sft_loss, params, rng, sft_epochs, lr, grad_accum, True)
    if sft_losses:
        import sys
        print(f"[GRPO] SFT warm-start done ({sft_epochs} ep, last_loss={sft_losses[-1]:.4f}, "
              f"elapsed={time.perf_counter() - start:.1f}s)", file=sys.stderr, flush=True)
    optimizer = torch.optim.AdamW(params, lr=grpo_lr)
    optimizer.zero_grad(set_to_none=True)
    losses, rewards, kls, rates = [], [], [], []
    updates = 0
    for ep in range(grpo_epochs):
        pending = 0
        ep_start = len(rewards)
        for row in rng.sample(rows, len(rows)):
            loss, reward, kl, verified, active = _grpo_group(
                model, tokenizer, train[row["scenario_id"]], row, forbidden,
                group_size=group_size, temperatures=temperatures, max_new_tokens=max_new_tokens,
                grad_accum=grad_accum, clip_eps=clip_eps, kl_beta=kl_beta,
            )
            losses.append(loss)
            rewards.append(reward)
            kls.append(kl)
            rates.append(verified)
            if active:
                pending += 1
            if pending == grad_accum:
                _step(optimizer, params)
                updates += 1
                pending = 0
        if pending:
            _step(optimizer, params, scale=grad_accum / pending)
            updates += 1
        import sys
        ep_rew = sum(rewards[ep_start:]) / max(1, len(rewards) - ep_start)
        ep_ver = sum(rates[ep_start:]) / max(1, len(rates) - ep_start)
        print(f"[GRPO] Epoch {ep + 1}/{grpo_epochs} done: mean_reward={ep_rew:+.3f}, "
              f"unaided_verified={ep_ver:.1%}, updates={updates}, "
              f"elapsed={time.perf_counter() - start:.1f}s", file=sys.stderr, flush=True)

    return _save_training(
        model, tokenizer, output_dir, start, model_key, algorithm="grpo", seed=seed,
        train_examples=len(rows), init_adapter=str(init_adapter) if init_adapter is not None else None,
        sft_epochs=sft_epochs, grpo_epochs=grpo_epochs, group_size=group_size,
        temperatures=list(temperatures), lr=lr, grpo_lr=grpo_lr, kl_beta=kl_beta, clip_eps=clip_eps,
        grad_accum=grad_accum, lora_r=lora_r, lora_alpha=lora_alpha, lora_dropout=lora_dropout,
        qlora=qlora, max_new_tokens=max_new_tokens, cosine_schedule=True, sft_losses=sft_losses,
        grpo_losses=losses, grpo_mean_rewards=rewards, grpo_kl_values=kls,
        grpo_verified_rates=rates, grpo_optimizer_steps=updates,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--train", action="store_true")
    parser.add_argument("--algo", choices=("sft_dpo", "grpo"), default="sft_dpo")
    parser.add_argument("--model", choices=LOCAL_MODELS, default="qwen-1.5b")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT))
    parser.add_argument("--samples-per-scenario", type=int, default=2)
    parser.add_argument("--temperatures", type=lambda s: _temperatures(s.split(",")))
    parser.add_argument("--max-pairs-per-scenario", type=int)
    parser.add_argument("--sft-epochs", type=int, default=2)
    parser.add_argument("--dpo-epochs", type=int, default=1)
    parser.add_argument("--grpo-epochs", type=int, default=2)
    parser.add_argument("--group-size", type=int, default=4)
    parser.add_argument("--kl-beta", type=float, default=0.04)
    parser.add_argument("--clip-eps", type=float, default=0.2)
    parser.add_argument("--grad-accum", type=int)
    parser.add_argument("--lr", type=float)
    parser.add_argument("--dpo-lr", type=float, default=5e-5)
    parser.add_argument("--grpo-lr", type=float, default=2e-5)
    parser.add_argument("--beta", type=float, default=0.1)
    parser.add_argument("--length-norm", action="store_true")
    parser.add_argument("--dpo-sft-weight", type=float, default=0.0)
    parser.add_argument("--lora-dropout", type=float)
    parser.add_argument("--lora-r", type=int, default=16)
    parser.add_argument("--lora-alpha", type=int, default=32)
    parser.add_argument("--cosine", action="store_true")
    parser.add_argument("--init-adapter", type=Path)
    parser.add_argument("--qlora", action="store_true")
    args = parser.parse_args()
    if not (args.collect or args.train):
        parser.error("Choose --collect, --train, or both")
    online = args.algo == "grpo"
    if args.train and not online and args.init_adapter:
        parser.error("--init-adapter requires --algo grpo for training")
    data_file = args.output / "rlvr_data.json"
    if args.collect:
        _train_inventory()
        generate, meta, cleanup = load_model_with_adapter(
            args.model, args.init_adapter, sample=True, qlora=args.qlora,
        )
        try:
            sft, pairs = collect_rlvr_data(
                generate, samples_per_scenario=args.samples_per_scenario,
                temperatures=args.temperatures, max_pairs_per_scenario=args.max_pairs_per_scenario,
            )
        finally:
            cleanup()
        data = dict(model=meta, sft_examples=sft, dpo_pairs=pairs,
                    samples_per_scenario=args.samples_per_scenario, temperatures=args.temperatures,
                    max_pairs_per_scenario=args.max_pairs_per_scenario)
        args.output.mkdir(parents=True, exist_ok=True)
        data_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"Collected {len(sft)} examples and {len(pairs)} preferences in {data_file}")
    elif args.train and not online:
        if not data_file.exists():
            parser.error(f"Run --collect first to create {data_file}")
        data = json.loads(data_file.read_text(encoding="utf-8"))
    if not args.train:
        return

    options = dict(model_key=args.model, output_dir=args.output, sft_epochs=args.sft_epochs,
                   qlora=args.qlora, lora_r=args.lora_r, lora_alpha=args.lora_alpha)
    for key in ("lr", "grad_accum", "lora_dropout"):
        if getattr(args, key) is not None:
            options[key] = getattr(args, key)
    if online:
        if args.temperatures is not None:
            options["temperatures"] = args.temperatures
        report = train_grpo_rlvr(
            **options, init_adapter=args.init_adapter, group_size=args.group_size,
            grpo_epochs=args.grpo_epochs, grpo_lr=args.grpo_lr, kl_beta=args.kl_beta,
            clip_eps=args.clip_eps,
        )
    else:
        report = train_lora_rlvr(
            data["sft_examples"], data["dpo_pairs"], **options, dpo_epochs=args.dpo_epochs,
            dpo_lr=args.dpo_lr, length_norm=args.length_norm, dpo_sft_weight=args.dpo_sft_weight,
            beta=args.beta, cosine_schedule=args.cosine,
        )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
