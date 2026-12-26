"""Integration test over an actual MCP stdio session."""
import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check():
    server = Path(__file__).with_name("review_server.py")
    params = StdioServerParameters(command=sys.executable, args=[str(server)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {
                "compare_strategies", "inspect_case", "trace_duplicate_bookings",
                "inspect_checkout", "suite_scorecard", "inspect_scenario",
            }

            async def query(name, **args):
                result = await session.call_tool(name, args)
                assert not result.isError, result.content
                return result.structuredContent

            cases = (await query("compare_strategies"))["cases"]
            assert sum(c["solved"] for c in cases["profile"]) == 10
            assert sum(c["solved"] for c in cases["retry"]) == 7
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
            assert scorecard["strategies"]["diagnosed"]["false_edits"] == 0
            assert scorecard["strategies"]["diagnosed"]["repairs_verified"] == 2
            assert scorecard["strategies"]["baseline"]["repairs_verified"] == 1
            late = await query("inspect_scenario", scenario_id="late_arrivals")
            assert late["status"] == "review"
            assert late["patch_for_review"] and "daily_settlements.sql" in late["patch_for_review"]
            fanout = await query("inspect_scenario", scenario_id="checkout_fanout")
            assert fanout["status"] == "failed"
            assert fanout["patch_for_review"] is None
            assert fanout["holdout"]["tests"]["payments_reconcile"] == 1
            source = await query("inspect_scenario", scenario_id="broken_source")
            assert source["status"] == "blocked"
            assert source["telemetry"]["total_tokens"] == 0
            assert (await session.call_tool("inspect_scenario", {"scenario_id": "missing"})).isError
            print("Verified six MCP tools over stdio.")


if __name__ == "__main__":
    asyncio.run(check())
