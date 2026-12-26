"""Read-only MCP tools for the bundled Faultline evidence. No model or DB required."""
import csv
import json
from collections import Counter
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

ROOT = Path(__file__).resolve().parent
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
    return {
        "recorded": True,
        "strategies": {name: data["scorecard"] for name, data in SUITES.items()},
        "scenarios": [
            {
                "id": s["scenario"],
                "title": s["title"],
                "category": s["category"],
                "expected_status": s["expected_status"],
                "baseline_status": b["status"],
                "diagnosed_status": s["status"],
                "false_edit": s["telemetry"]["false_edit"] or b["telemetry"]["false_edit"],
            }
            for s, b in zip(SUITES["diagnosed"]["scenarios"], SUITES["baseline"]["scenarios"], strict=True)
        ],
    }


@SERVER.tool()
def inspect_scenario(scenario_id: str, strategy: Literal["baseline", "diagnosed"] = "diagnosed") -> dict[str, Any]:
    """Inspect one recorded dbt scenario run, including AST findings, attempts, holdout and telemetry."""
    for item in SUITES[strategy]["scenarios"]:
        if item["scenario"] == scenario_id:
            return {
                "recorded": True,
                "strategy": strategy,
                "scenario": item["scenario"],
                "title": item["title"],
                "category": item["category"],
                "expected_status": item["expected_status"],
                "status": item["status"],
                "findings": item.get("before", {}).get("findings", []),
                "telemetry": item["telemetry"],
                "attempts": len(item.get("attempts", [])),
                "holdout": item.get("holdout"),
                "patch_for_review": item.get("patch"),
            }
    raise ValueError("Unknown scenario ID. Use suite_scorecard to list available scenarios.")


if __name__ == "__main__":
    SERVER.run(transport="stdio")
