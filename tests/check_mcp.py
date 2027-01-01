"""Integration test over an actual MCP stdio session."""
import asyncio
import math
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


ROOT = Path(__file__).resolve().parents[1]
PYTHONPATH = os.pathsep.join(filter(None, (str(ROOT / "src"), os.getenv("PYTHONPATH"))))


async def check():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "faultline.serving.review_server"],
        env=dict(os.environ, PYTHONPATH=PYTHONPATH),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {
                "compare_strategies", "inspect_case", "trace_duplicate_bookings",
                "inspect_checkout", "suite_scorecard", "inspect_scenario", "scaling_benchmark",
            }

            async def query(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            cases = (await query("compare_strategies"))["cases"]
            assert {c["case_id"] for c in cases["profile"]} == {c["case_id"] for c in cases["retry"]}
            assert sum(c["solved"] for c in cases["profile"]) > sum(c["solved"] for c in cases["retry"])
            assert (await query("inspect_case", case_id="boundary"))["solved"]
            assert not (await query("inspect_case", case_id="boundary", strategy="retry"))["solved"]
            assert (await session.call_tool("inspect_case", {"case_id": "missing"})).isError
            duplicate = await query("trace_duplicate_bookings")
            original = await query("inspect_checkout", stage="incident")
            assert duplicate["joined_cents"] == original["snapshot"]["booked"]
            assert duplicate["expected_cents"] == original["snapshot"]["expected_booked"]
            assert duplicate["excess_cents"] == 19000
            assert "patch_for_review" not in original
            unseen = await query("inspect_checkout", stage="holdout")
            assert "channel_revenue.sql" in unseen["patch_for_review"]
            assert not any(unseen["snapshot"]["tests"].values())

            scorecard = await query("suite_scorecard")
            assert set(scorecard["strategies"]) == {"baseline", "diagnosed"}
            scenarios = scorecard["scenarios"]
            assert len({s["id"] for s in scenarios}) == len(scenarios)
            for name, card in scorecard["strategies"].items():
                assert card["false_edits"] == 0
                assert card["controls_safe"] == card["controls_total"] > 0
                recorded = [s for s in scenarios if s[f"{name}_status"] is not None]
                assert len(recorded) == card["scenarios_total"]
                assert sum(s[f"{name}_status"] == "review" for s in recorded) == card["repairs_verified"]
                for row in recorded:
                    detail = await query("inspect_scenario", scenario_id=row["id"], strategy=name)
                    assert detail["status"] == row[f"{name}_status"]
                    if detail["status"] != "review":
                        assert detail["patch_for_review"] is None
            late = await query("inspect_scenario", scenario_id="late_arrivals")
            assert late["status"] == "review"
            assert late["patch_for_review"] and "daily_settlements.sql" in late["patch_for_review"]
            assert not any(late["holdout"]["tests"].values())
            source = await query("inspect_scenario", scenario_id="broken_source")
            assert source["status"] == "blocked"
            assert source["telemetry"]["total_tokens"] == 0
            assert (await session.call_tool("inspect_scenario", {"scenario_id": "missing"})).isError

            runs = (await query("scaling_benchmark"))["runs"]
            assert len(runs) >= 2
            assert {r["strategy"] for r in runs} == {"baseline", "diagnosed"}
            for run in runs:
                assert run["model_key"] and run["model_label"] and run["params_b"] > 0
                verified = run["repairs_verified"]
                assert 0 <= verified <= run["repairs_total"]
                assert 0 <= run["holdout_caught"] <= run["repairs_total"] - verified
                assert run["false_edits"] == 0
                assert run["controls_safe"] == run["controls_total"] > 0
                for metric in ("total_prompt_tokens", "total_completion_tokens", "total_decoding_ms", "ref_api_usd"):
                    assert math.isfinite(run[metric]) and run[metric] >= 0
                unit_cost = round(run["ref_api_usd"] / verified, 6) if verified else None
                assert run["usd_per_verified_repair"] == unit_cost
            print(f"Verified seven MCP tools over stdio ({len(scenarios)} scenarios, {len(runs)} runs).")


if __name__ == "__main__":
    asyncio.run(check())
