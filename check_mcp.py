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
                "compare_strategies", "inspect_case", "trace_duplicate_bookings", "inspect_checkout"}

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
            print("Verified four MCP tools over stdio.")


if __name__ == "__main__":
    asyncio.run(check())
