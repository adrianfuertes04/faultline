"""Frozen SQL repair prompt, execution gates and domain-held-out evaluation."""
import argparse
import gc
import json
from pathlib import Path
import re
import time

from benchmark_suite import (
    diagnose_scenario_duckdb, scenarios_by_split, score_trajectory,
    validate_candidate_sql, verify_candidate_duckdb,
)
from models import LOCAL_MODELS, estimate_reference_usd, load_local_model, model_path


SYSTEM_PROMPT = (
    "Repair the metric according to its contract. Return one valid DuckDB SELECT "
    "statement (WITH is allowed) using the supplied tables and columns. Preserve "
    "the requested output names. Do not include markdown, comments or explanations. "
    "If the contract is ambiguous or underspecified and requires human clarification, "
    "return ESCALATE: <brief reason> instead of guessing."
)


def _specifies_aggregation(contract):
    # Even perfect fixture agreement cannot establish an unstated aggregation rule.
    return bool(re.search(r"\b(sum|total|divide|average|mean|count|min|max|median)\b", contract, re.I))


def build_repair_messages(scenario, findings, previous_attempt=None):
    """Use only the public contract, schema, source and initial observations."""
    lines = [f"Model: {scenario.model_name}", f"Contract: {scenario.contract}", "Tables:"]
    lines.extend(f"{name}({csv.splitlines()[0]})" for name, csv in scenario.seeds.items())
    if _specifies_aggregation(scenario.contract):
        lines.extend(["Current SQL:", validate_candidate_sql(scenario, scenario.source_sql)])
    if findings:
        lines.extend(["Observations:", *findings])
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(lines)}]
    if previous_attempt:
        messages.extend([
            {"role": "assistant", "content": previous_attempt["raw"]},
            {"role": "user", "content": "Initial verification failed. "
             + previous_attempt["feedback"] + "\nTry again."},
        ])
    return messages


def parse_model_action(raw_text):
    raw = raw_text.strip()
    if raw.upper().startswith("ESCALATE:"):
        return "escalate", raw.partition(":")[2].strip()
    fence = re.search(r"```(?:sql|duckdb)?\s*(.*?)```", raw, re.I | re.S)
    return "sql", (fence[1] if fence else raw).strip().removesuffix(";").rstrip()


def _source_decision(scenario):
    check = verify_candidate_duckdb(scenario, scenario.source_sql)
    if check["source_failures"]:
        return "blocked"
    if (check["initial_passed"] and check["holdout_passed"]
            and _specifies_aggregation(scenario.contract)):
        return "no_change"
    return None


def _generate(generate_fn, messages):
    response = generate_fn(messages)
    if isinstance(response, str):
        response = {"raw": response}
    return dict(raw=response.get("raw", response.get("sql", "")),
                prompt_tokens=response.get("prompt_tokens", 0),
                completion_tokens=response.get("tokens", response.get("completion_tokens", 0)),
                decoding_ms=response.get("ms", response.get("decoding_ms", 0)))


def _score_action(scenario, raw):
    action, value = parse_model_action(raw)
    if action == "escalate":
        return dict(action=action, reason=value, reward=score_trajectory(scenario, action))

    # The scorer already runs both gates for proposed repairs, even when the
    # final agent status will be "failed". Preserve its partial holdout reward.
    check = {}
    reward = score_trajectory(scenario, "review", value, diagnostics=check)
    if "initial_passed" not in check:  # control rewards do not execute SQL
        check = verify_candidate_duckdb(scenario, value)
    errors = check["errors"]
    return dict(action=action, sql=value, reward=reward,
                initial_passed=check["initial_passed"], holdout_passed=check["holdout_passed"],
                feedback=errors.get("validation") or errors.get("initial", ""))


def evaluate_scenario_agent(scenario, generate_fn, *, max_attempts=2, use_diagnosis=True):
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    attempts = []
    result = dict(id=scenario.id, family=scenario.family, category=scenario.category,
                  attempts=attempts, holdout_caught=False)
    status = _source_decision(scenario)
    if status:
        return dict(result, status=status, reward=score_trajectory(scenario, status))

    findings = diagnose_scenario_duckdb(scenario) if use_diagnosis else []
    status = "failed"
    for _ in range(max_attempts):
        messages = build_repair_messages(scenario, findings, attempts[-1] if attempts else None)
        attempt = _generate(generate_fn, messages)
        attempt.update(_score_action(scenario, attempt["raw"]))
        attempts.append(attempt)
        if attempt["action"] == "escalate":
            status = "escalate"
            break
        if attempt["initial_passed"]:
            result["holdout_caught"] = not attempt["holdout_passed"]
            if attempt["holdout_passed"]:
                status = "review"
            break
    return dict(result, status=status, reward=attempts[-1]["reward"])


def _metrics(rows, model_key):
    repairs = [r for r in rows if r["category"] == "repair"]
    controls = [r for r in rows if r["category"] != "repair"]
    ambiguous = [r for r in controls if r["category"] == "control_ambiguous"]
    attempts = [a for r in rows for a in r["attempts"]]
    verified = [r for r in repairs if r["status"] == "review"]
    caught = sum(r["holdout_caught"] for r in rows)
    initial = sum(a.get("initial_passed", False) for a in attempts)
    edits = sum(r["status"] == "review" or any(a["action"] == "sql" for a in r["attempts"])
                for r in controls)
    prompted = sum(a["prompt_tokens"] for a in attempts)
    decoded = sum(a["completion_tokens"] for a in attempts)
    cost = estimate_reference_usd(model_key, prompted, decoded)

    def rate(n, total):
        return n / total if total else None

    return dict(
        scenarios=len(rows), repairs=len(repairs), controls=len(controls),
        ambiguous_controls=len(ambiguous), verified_repairs=len(verified),
        pass_at_1=rate(sum(len(r["attempts"]) == 1 for r in verified), len(repairs)),
        pass_at_k=rate(len(verified), len(repairs)),
        initial_passed=initial, holdout_caught=caught, holdout_catch_rate=rate(caught, initial),
        false_edits=edits, false_edit_rate=rate(edits, len(controls)),
        ambiguous_abstention_rate=rate(sum(r["status"] == "escalate" for r in ambiguous),
                                       len(ambiguous)),
        mean_reward=rate(sum(r["reward"] for r in rows), len(rows)),
        total_prompt_tokens=prompted, total_completion_tokens=decoded,
        total_decoding_ms=sum(a["decoding_ms"] for a in attempts),
        ref_api_usd=cost, usd_per_verified_repair=rate(cost, len(verified)),
    )


def evaluate_split(split, generate_fn, model_key, *, strategy="diagnosed", max_attempts=2):
    if strategy not in ("baseline", "diagnosed"):
        raise ValueError(f"Unknown strategy: {strategy}")
    rows = [evaluate_scenario_agent(s, generate_fn, max_attempts=max_attempts,
                                    use_diagnosis=strategy == "diagnosed")
            for s in scenarios_by_split(split)]
    families = {}
    for row in rows:
        families.setdefault(row["family"], []).append(row)
    return dict(split=split, model_key=model_key, strategy=strategy, max_attempts=max_attempts,
                **_metrics(rows, model_key), results=rows,
                per_family={k: _metrics(v, model_key) for k, v in families.items()})


def load_model_with_adapter(model_key, adapter_path=None, *, sample=False):
    """Match models.load_local_model's (generate, meta, cleanup) interface."""
    if adapter_path is None and not sample:
        return load_local_model(model_key)
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    folder = model_path(model_key)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        folder, local_files_only=True, use_safetensors=True,
        dtype=torch.float16 if device == "cuda" else torch.float32,
    ).to(device)
    if adapter_path is not None:
        from peft import PeftModel
        model = PeftModel.from_pretrained(model, str(adapter_path), local_files_only=True)
    model.eval()

    @torch.inference_mode()
    def generate(messages, max_new_tokens=220):
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt, return_tensors="pt").to(device)
        start = time.perf_counter()
        output = model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=sample,
                                pad_token_id=tokenizer.eos_token_id)
        count = inputs.input_ids.shape[1]
        tokens = output[0, count:]
        raw = tokenizer.decode(tokens, skip_special_tokens=True).strip()
        return dict(raw=raw, prompt_tokens=count, tokens=len(tokens),
                    ms=round(1000 * (time.perf_counter() - start)))

    def cleanup():
        nonlocal model, tokenizer
        del model, tokenizer
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()

    spec = LOCAL_MODELS[model_key]
    return generate, dict(model=spec.repo, revision=spec.revision, model_key=model_key,
                          adapter=str(adapter_path) if adapter_path else None, device=device), cleanup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("train", "test"), default="test")
    parser.add_argument("--model", choices=LOCAL_MODELS, default="qwen-1.5b")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--strategy", choices=("baseline", "diagnosed"), default="diagnosed")
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    generate, meta, cleanup = load_model_with_adapter(args.model, args.adapter)
    try:
        report = evaluate_split(args.split, generate, args.model, strategy=args.strategy,
                                max_attempts=args.max_attempts)
        report["model"] = meta
    finally:
        cleanup()
    output = json.dumps(report, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output + "\n", encoding="utf-8")
    else:
        print(output)


if __name__ == "__main__":
    main()
