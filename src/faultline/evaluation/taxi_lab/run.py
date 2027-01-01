"""Bounded SQL repair loop. February is scored only after inference ends."""
import argparse
import json
import os
import re
import time

os.environ["USE_TF"] = "0"
os.environ["HF_HUB_OFFLINE"] = "1"

from faultline.evaluation.taxi_lab.cases import CASES
from faultline.evaluation.taxi_lab.fetch import CACHE, NAME, REVISION
from faultline.evaluation.taxi_lab.grader import Warehouse, grade, COLUMNS
from faultline.paths import REPO_ROOT

SYSTEM = """You repair incorrect DuckDB SQL metrics. Respond with exactly one corrected SQL SELECT.
No explanation. Return two columns: the group key and the numeric metric.
Only table: trips({schema}). pickup and dropoff are zone IDs. passengers can be NULL.
Use GROUP BY. No aliases, CTE, ORDER BY, LIMIT or subqueries. Do not round."""
ROOT = REPO_ROOT


def load():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    device = "cuda" if torch.cuda.is_available() else "cpu"
    tokenizer = AutoTokenizer.from_pretrained(CACHE / "model", local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(
        CACHE / "model", local_files_only=True, use_safetensors=True,
        dtype=torch.float16 if device == "cuda" else torch.float32,
    ).to(device).eval()

    @torch.inference_mode()
    def generate(messages, max_new_tokens=128):
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt, return_tensors="pt").to(device)
        start = time.perf_counter()
        output = model.generate(**inputs, max_new_tokens=max_new_tokens, do_sample=False,
                                pad_token_id=tokenizer.eos_token_id)
        tokens = output[0, inputs.input_ids.shape[1]:]
        raw = tokenizer.decode(tokens, skip_special_tokens=True).strip()
        match = re.search(r"```(?:sql)?\s*(.*?)```", raw, re.I | re.S)
        sql = (match.group(1) if match else raw).strip().rstrip(";")
        return {"sql": sql, "raw": raw, "prompt_tokens": int(inputs.input_ids.shape[1]),
                "tokens": len(tokens), "ms": round(1000 * (time.perf_counter() - start))}

    return generate, dict(device=torch.cuda.get_device_name() if device == "cuda" else "CPU",
                          torch=str(torch.__version__), model=NAME, revision=REVISION)


def profile(jan):
    definitions = dict(zip(COLUMNS, [
        "taxi operator ID", "origin zone", "destination zone",
        "reported rider count, nullable", "trip distance in miles",
        "numeric payment code", "meter fare before extras", "recorded tip",
        "final charge already including fare, recorded tip and fees"
    ], strict=True))
    lines = []
    for column, meaning in definitions.items():
        dtype, low, high, missing = jan.db.execute(
            f"SELECT typeof(MIN({column})), MIN({column}), MAX({column}), "
            f"COUNT(*) - COUNT({column}) FROM trips"
        ).fetchone()
        lines.append(f"{column}: {meaning}, {dtype}, range [{low}, {high}], {missing} nulls")
    return "\n".join(lines)


def repair(case, jan, generate, context=None):
    expected = jan.query(case.reference)
    passed, initial = grade(jan, case.broken, expected)
    if passed:
        raise ValueError(f"{case.id} is not a failing case")
    messages = [{"role": "system", "content": SYSTEM.format(schema=", ".join(COLUMNS))},
                {"role": "user", "content": f"Contract: {case.contract}\nIncorrect SQL: {case.broken}"}]
    attempts = []
    for _ in range(3):
        attempt = generate(messages)
        ok, feedback = grade(jan, attempt["sql"], expected)
        attempts.append(dict(**attempt, passed=ok, feedback=feedback))
        if ok:
            break
        if context:
            messages = [
                {"role": "system", "content": SYSTEM.format(schema=", ".join(COLUMNS))},
                {"role": "user", "content": (
                    f"Catalog and data profile:\n{context}\n"
                    f"Rejected SQL: {attempt['sql']}\nTest: {feedback}\n"
                    "Independently implement the specification from scratch. "
                    "Each row is one trip. Use only requested filters. "
                    "Use explicit comparison operators for numeric bounds.\n"
                    f"Specification: {case.contract}\nReturn corrected SQL only."
                )}]
            continue
        messages += [{"role": "assistant", "content": attempt["raw"]},
                     {"role": "user", "content": f"Test failed: {feedback}\nFix the SQL. Return only SQL."}]
    return dict(id=case.id, contract=case.contract, broken=case.broken, initial=initial, attempts=attempts)


def score(results, feb):
    for case, record in zip(CASES, results, strict=True):
        assert case.id == record["id"]
        expected = feb.query(case.reference)
        for attempt in record["attempts"]:
            ok, report = grade(feb, attempt["sql"], expected)
            attempt.update(holdout=ok, holdout_report=report)
        record["solved"] = all(record["attempts"][-1][k] for k in ("passed", "holdout"))
        record["first"] = all(record["attempts"][0][k] for k in ("passed", "holdout"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    generate, meta = load()
    jan = Warehouse(1)
    context = profile(jan) if args.profile else None
    meta["context"] = context
    results = []
    for case in CASES:
        record = repair(case, jan, generate, context)
        results.append(record)
        print(case.id, len(record["attempts"]), record["attempts"][-1]["passed"],
              record["attempts"][-1]["sql"][:160], flush=True)
    jan.db.close()
    feb = Warehouse(2)
    score(results, feb)
    payload = dict(**meta, rows=[jan.rows, feb.rows], cases=results)
    folder = ROOT / "runs"
    folder.mkdir(exist_ok=True)
    (folder / "latest.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("First try:", sum(r["first"] for r in results), "Verified:", sum(r["solved"] for r in results))
