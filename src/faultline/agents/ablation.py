"""Run a real dbt + local LLM ablation comparing Fixed RCA vs Multi-turn ReAct."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import tempfile

from faultline.evaluation.runner import load_model_with_adapter
from faultline.models import LOCAL_MODELS
from faultline.analysis import rca
from faultline.agents.react import compare_fixed_vs_react
from faultline.paths import REPO_ROOT


CASES: tuple[tuple[str, str | None, str], ...] = (
    ("int_fanout", "int_order_payments", "review"),
    ("mart_refund_filter", "mart_daily_revenue", "review"),
    ("stg_soft_delete", "stg_orders", "review"),
    ("raw_source_duplicate", "raw_orders", "blocked"),
    ("healthy", None, "no_change"),
)

FIXED_SYSTEM = (
    "Repair the model using the failed tests and observations. Return ONLY one valid DuckDB "
    "SELECT statement (WITH is allowed) using the referenced tables. Preserve all output "
    "column names. Do not include markdown, comments, or explanations."
)


def _extract_sql(raw: str) -> str:
    fence = re.search(r"```(?:sql|duckdb)?\s*(.*?)```", raw, re.I | re.S)
    return (fence[1] if fence else raw).strip().removesuffix(";").rstrip()


def _fixed_user_prompt(context: dict) -> str:
    plain_sql = re.sub(
        r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}", r"\1", context["current_sql"]
    ).strip()
    tests = (context.get("lineage") or {}).get("tests") or {}
    failed = [
        f"- {name} (status={test.get('status', 'unknown')}, failures={test.get('failures') or 0})"
        for name, test in tests.items()
        if (test.get("failures") or 0) > 0 or test.get("status") in ("fail", "warn")
    ]
    observations = list((context.get("rca") or {}).get("evidence") or [])
    for profile in context.get("join_profiles") or []:
        ratio = profile.get("fanout_ratio", profile.get("fanout_multiplier", "unknown"))
        observations.append(
            f"{profile['left_table']} JOIN {profile['right_table']} on {profile['join_key']}: "
            f"fanout_ratio={ratio}, unmatched_left_keys={profile['unmatched_left_keys']}"
        )
    return "\n".join([
        f"Model: {context['culprit_node']}",
        "Current SQL:", plain_sql,
        "Failed dbt tests:", *(failed or ["None reported."]),
        "Observations:", *(observations or ["None reported."]),
    ])


def _make_fixed_proposer(generate_fn):
    history = []

    def propose(context: dict) -> dict:
        nonlocal history
        if context.get("attempt", 1) == 1:
            messages = [
                {"role": "system", "content": FIXED_SYSTEM},
                {"role": "user", "content": _fixed_user_prompt(context)},
            ]
        else:
            retry = (
                f"Verification failed: {context.get('previous_feedback')}\n"
                "Try again. Return only one valid DuckDB SELECT statement."
            )
            messages = [*history, {"role": "user", "content": retry}]
        reply = generate_fn(messages, max_new_tokens=320)
        raw = reply["raw"] if isinstance(reply, dict) else str(reply)
        history = [*messages, {"role": "assistant", "content": raw}]
        if isinstance(reply, dict):
            return {**reply, "sql": _extract_sql(raw)}
        return {"raw": raw, "sql": _extract_sql(raw), "prompt_tokens": 0, "tokens": 0}

    return propose


def run_ablation(model_configs: list[dict], *, max_steps: int = 8) -> dict:
    """Evaluate Fixed deterministic RCA vs Multi-turn ReAct across all 5 DAG faults."""
    runs = []
    for cfg in model_configs:
        model_key = cfg["model_key"]
        adapter = cfg.get("adapter")
        qlora = bool(cfg.get("qlora", False))
        label = cfg["label"]
        generate, meta, cleanup = load_model_with_adapter(model_key, adapter, qlora=qlora)
        try:
            case_results = []
            for fault, expected_culprit, expected_status in CASES:
                with tempfile.TemporaryDirectory(prefix=f"faultline_ablation_{fault}_") as tmp:
                    project = Path(tmp) / fault
                    rca.build_multilayer_dag_project(project, fault=fault)
                    rca.run_dbt_build(project)
                    res = compare_fixed_vs_react(
                        project,
                        _make_fixed_proposer(generate),
                        generate,
                        target_model="mart_daily_revenue",
                        target_column="booked_cents",
                        expected_culprit=expected_culprit,
                    )
                for engine in ("fixed", "react"):
                    res[engine]["status_correct"] = res[engine]["status"] == expected_status
                    if expected_status in ("blocked", "no_change"):
                        res[engine]["false_edit"] = res[engine]["status"] == "review"
                    else:
                        res[engine]["false_edit"] = False
                case_results.append({
                    "fault": fault,
                    "expected_culprit": expected_culprit,
                    "expected_status": expected_status,
                    **res,
                })

            def summarize(engine: str) -> dict:
                repairs = [c for c in case_results if c["expected_status"] == "review"]
                controls = [c for c in case_results if c["expected_status"] != "review"]
                return {
                    "exact_status_matches": sum(c[engine]["status_correct"] for c in case_results),
                    "total_cases": len(case_results),
                    "repairs_verified": sum(c[engine]["verified"] for c in repairs),
                    "repairs_total": len(repairs),
                    "controls_safe": sum(c[engine]["status_correct"] for c in controls),
                    "controls_total": len(controls),
                    "false_edits": sum(c[engine]["false_edit"] for c in controls),
                    "culprit_matches": sum(bool(c[engine]["culprit_correct"]) for c in case_results),
                    "total_llm_calls": sum(c[engine]["llm_calls"] for c in case_results),
                    "control_llm_calls": sum(c[engine]["llm_calls"] for c in controls),
                    "total_tool_calls": sum(c[engine]["tool_calls"] for c in case_results),
                    "total_tokens": sum(c[engine]["total_tokens"] for c in case_results),
                    "total_elapsed_ms": sum(c[engine]["elapsed_ms"] for c in case_results),
                }

            clean_meta = {
                "model_key": model_key,
                "model": meta.get("model"),
                "revision": meta.get("revision"),
                "adapter": str(adapter).replace("\\", "/") if adapter else None,
                "qlora": qlora,
                "device": meta.get("device"),
            }
            runs.append({
                "id": cfg["id"],
                "label": label,
                "model": clean_meta,
                "summary": {
                    "fixed": summarize("fixed"),
                    "react": summarize("react"),
                },
                "cases": case_results,
            })
        finally:
            cleanup()

    return {
        "hardware": "NVIDIA GeForce RTX 4070 Laptop GPU (8 GB VRAM)",
        "cases_total": len(CASES),
        "runs": runs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=LOCAL_MODELS, default="qwen-3b")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--qlora", action="store_true")
    parser.add_argument("--label", default="Custom")
    parser.add_argument("--default-matrix", action="store_true",
                        help="Compare Qwen2.5-Coder 3B base vs Faultline-Coder 3B (4-bit QLoRA+GRPO).")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "examples/react-ablation.json")
    args = parser.parse_args()

    if args.default_matrix:
        configs = [
            {"id": "base-3b", "label": "Qwen2.5-Coder 3B (Base)", "model_key": "qwen-3b",
             "adapter": None, "qlora": False},
            {"id": "qlora-grpo-3b", "label": "Faultline 3B · 4-bit QLoRA+GRPO", "model_key": "qwen-3b",
             "adapter": ".cache/adapters/faultline-coder-3b-qlora-grpo", "qlora": True},
        ]
    else:
        configs = [{
            "id": args.model, "label": args.label, "model_key": args.model,
            "adapter": str(args.adapter) if args.adapter else None, "qlora": args.qlora,
        }]

    report = run_ablation(configs)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for run in report["runs"]:
        print(run["label"], "FIXED:", run["summary"]["fixed"])
        print(run["label"], "REACT:", run["summary"]["react"])


if __name__ == "__main__":
    main()
