"""Read-only MCP tools for the bundled Faultline evidence. No model or DB required."""
import csv
import json
from collections import Counter
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from faultline.models import LOCAL_MODELS, estimate_reference_usd
from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT
SERVER = FastMCP("Faultline")
REPORTS = {
    key: json.loads((ROOT / "reports" / f"{key}.json").read_text(encoding="utf-8"))
    for key in ("retry", "profile")
}
CHECKOUT = json.loads((ROOT / "examples/checkout.json").read_text(encoding="utf-8"))
SUITES = {
    "diagnosed": json.loads((ROOT / "examples/suite.json").read_text(encoding="utf-8")),
    "baseline": json.loads((ROOT / "examples/suite-baseline.json").read_text(encoding="utf-8")),
}
SCENARIOS = {
    name: {s["scenario"]: s for s in suite["scenarios"]}
    for name, suite in SUITES.items()
}
SCALING = ROOT / "examples/scaling.json"
SCALING_FIELDS = (
    "model_key", "model_label", "params_b", "strategy", "repairs_verified", "repairs_total",
    "holdout_caught", "controls_safe", "controls_total", "false_edits", "total_prompt_tokens",
    "total_completion_tokens", "total_decoding_ms", "ref_api_usd", "usd_per_verified_repair",
)


@SERVER.tool()
def compare_strategies() -> dict[str, Any]:
    """List recorded SQL benchmark case IDs, outcomes and token costs for both strategies."""
    results = {}
    for name, run in REPORTS.items():
        results[name] = [
            {"case_id": c["id"], "solved": c["solved"], "attempts": len(c["attempts"]),
             "output_tokens": sum(a["tokens"] for a in c["attempts"])}
            for c in run["cases"]
        ]
    return {"model": REPORTS["profile"]["model"], "recorded": True, "cases": results}


@SERVER.tool()
def inspect_case(case_id: str, strategy: Literal["retry", "profile"] = "profile") -> dict[str, Any]:
    """Show one recorded SQL repair with original SQL, attempts and January/February checks."""
    for case in REPORTS[strategy]["cases"]:
        if case["id"] == case_id:
            return case
    raise ValueError("Unknown case ID. Use compare_strategies to see the available IDs.")


def read_seed(name):
    with (ROOT / "warehouse" / "seeds" / name).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@SERVER.tool()
def trace_duplicate_bookings() -> dict[str, Any]:
    """Compute excess booking cents by order from the original synthetic checkout seeds."""
    counts = Counter(p["order_id"] for p in read_seed("payments.csv"))
    affected = []
    expected = 0
    for order in read_seed("orders.csv"):
        key = order["order_id"]
        amount = int(order["order_cents"])
        expected += amount
        if counts[key] > 1:
            affected.append(dict(order_id=key, channel=order["channel"], events=counts[key],
                                 excess_cents=(counts[key] - 1) * amount))
    excess = sum(row["excess_cents"] for row in affected)
    return dict(expected_cents=expected, joined_cents=expected + excess, excess_cents=excess,
                affected_orders=affected, synthetic=True)


@SERVER.tool()
def inspect_checkout(stage: Literal["incident", "first", "repair", "holdout"]) -> dict[str, Any]:
    """Return recorded dbt checks. The verified Git patch is available at the holdout stage."""
    snapshot = {
        "incident": CHECKOUT["before"], "first": CHECKOUT["attempts"][0]["result"],
        "repair": CHECKOUT["after"], "holdout": CHECKOUT["holdout"],
    }[stage]
    result = {"stage": stage, "recorded": True, "snapshot": snapshot}
    if stage == "holdout":
        result["patch_for_review"] = CHECKOUT["patch"]
    return result


@SERVER.tool()
def suite_scorecard() -> dict[str, Any]:
    """Compare recorded multi-scenario dbt evaluations (baseline vs AST+cardinality diagnosed)."""
    diagnosed, baseline = SCENARIOS["diagnosed"], SCENARIOS["baseline"]
    scenarios = []
    for key, item in (baseline | diagnosed).items():
        scenarios.append({
            "id": key,
            "title": item["title"],
            "category": item["category"],
            "expected_status": item["expected_status"],
            "baseline_status": baseline.get(key, {}).get("status"),
            "diagnosed_status": diagnosed.get(key, {}).get("status"),
            "false_edit": any(rows[key]["telemetry"]["false_edit"] for rows in SCENARIOS.values() if key in rows),
        })
    return {
        "recorded": True,
        "strategies": {name: data["scorecard"] for name, data in SUITES.items()},
        "scenarios": scenarios,
    }


@SERVER.tool()
def inspect_scenario(scenario_id: str, strategy: Literal["baseline", "diagnosed"] = "diagnosed") -> dict[str, Any]:
    """Inspect one recorded dbt scenario run, including AST findings, attempts, holdout and telemetry."""
    item = SCENARIOS[strategy].get(scenario_id)
    if item is None:
        raise ValueError("No recording for this scenario and strategy. Check suite_scorecard.")
    return {
        "recorded": True,
        "strategy": strategy,
        "scenario": item["scenario"],
        "title": item["title"],
        "category": item["category"],
        "expected_status": item["expected_status"],
        "status": item["status"],
        "findings": (item.get("before") or {}).get("findings", []),
        "telemetry": item["telemetry"],
        "attempts": len(item.get("attempts", [])),
        "holdout": item.get("holdout"),
        "patch_for_review": item.get("patch"),
    }


def scaling_row(run: dict[str, Any]) -> dict[str, Any]:
    card = run["scorecard"].copy()
    # The original six-scenario recordings used Qwen 1.5B for both strategies.
    key = card.setdefault("model_key", "qwen-1.5b")
    spec = LOCAL_MODELS.get(key)
    card.setdefault("model_label", spec.label if spec else key)
    card.setdefault("params_b", spec.params_b if spec else None)
    if "holdout_caught" not in card:
        card["holdout_caught"] = sum(
            1 for s in run["scenarios"]
            if s["category"] == "repair" and s["status"] == "failed"
            and any(n > 0 for n in (s.get("holdout") or {}).get("tests", {}).values())
        )
    if "ref_api_usd" not in card:
        card["ref_api_usd"] = estimate_reference_usd(
            key, card["total_prompt_tokens"], card["total_completion_tokens"]
        )
    verified = card["repairs_verified"]
    card.setdefault("usd_per_verified_repair", round(card["ref_api_usd"] / verified, 6) if verified else None)
    return {field: card[field] for field in SCALING_FIELDS}


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=True))
def scaling_benchmark() -> dict[str, Any]:
    """Compare recorded model and strategy outcomes, decoding time and estimated API costs."""
    if SCALING.is_file():
        runs = json.loads(SCALING.read_text(encoding="utf-8"))["runs"]
    else:
        runs = [SUITES["baseline"], SUITES["diagnosed"]]
    return {"recorded": True, "runs": [scaling_row(run) for run in runs]}


if __name__ == "__main__":
    SERVER.run(transport="stdio")
