"""Tests for ML anomaly detection, multi-layer dbt DAG RCA, and active MCP agent tools."""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import importlib.util
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import duckdb

ROOT = Path(__file__).resolve().parents[1]
PYTHONPATH = os.pathsep.join(filter(None, (str(ROOT / "src"), os.getenv("PYTHONPATH"))))
HAS_DBT = shutil.which("dbt") is not None
HAS_MCP = importlib.util.find_spec("mcp") is not None

if HAS_MCP:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from faultline.agents import tools as agent_tools
else:
    ClientSession = StdioServerParameters = stdio_client = agent_tools = None

from faultline.analysis import anomaly
from faultline.analysis import rca


def _make_30_day_revenue_series(
    anomaly_day_idx: int | None = None,
    multiplier: float = 1.0,
) -> list[dict[str, object]]:
    start = datetime.date(2025, 1, 1)
    points: list[dict[str, object]] = []
    for day in range(30):
        dt = (start + datetime.timedelta(days=day)).isoformat()
        # Mild realistic daily oscillation (~1.5%) around 100_000 cents
        val = 100000.0 + 1400.0 * math.sin(day * 0.7) + 400.0 * math.cos(day * 1.3)
        if anomaly_day_idx is not None and day == anomaly_day_idx:
            val *= multiplier
        points.append({"date": dt, "value": round(val, 2)})
    return points


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


class AnomalyDetectionTests(unittest.TestCase):
    def test_clean_30_day_series_produces_zero_alerts(self):
        points = _make_30_day_revenue_series()
        alerts = anomaly.detect_anomalies(points, metric_name="daily_revenue_cents")
        self.assertEqual(alerts, [])

    def test_35_percent_drop_flagged_as_drop(self):
        points = _make_30_day_revenue_series(anomaly_day_idx=24, multiplier=0.65)
        target_date = points[24]["date"]
        alerts = anomaly.detect_anomalies(points, metric_name="daily_revenue_cents")
        self.assertTrue(alerts, "Expected -35% drop to be flagged")
        matched = [a for a in alerts if a["date"] == target_date]
        self.assertEqual(len(matched), 1)
        alert = matched[0]
        required_keys = {
            "date",
            "metric",
            "observed",
            "expected",
            "z_score",
            "ewma_residual",
            "iforest_anomaly",
            "severity",
            "direction",
            "detectors_triggered",
        }
        self.assertTrue(required_keys.issubset(alert.keys()))
        self.assertEqual(alert["metric"], "daily_revenue_cents")
        self.assertEqual(alert["direction"], "drop")
        self.assertLess(alert["ewma_residual"], 0.0)
        self.assertLess(alert["z_score"], -3.0)
        self.assertTrue(len(alert["detectors_triggered"]) >= 2 or abs(alert["z_score"]) > 4.0)

    def test_40_percent_fanout_spike_flagged_as_spike(self):
        points = _make_30_day_revenue_series(anomaly_day_idx=26, multiplier=1.40)
        target_date = points[26]["date"]
        alerts = anomaly.detect_anomalies(points, metric_name="booked_cents")
        matched = [a for a in alerts if a["date"] == target_date]
        self.assertEqual(len(matched), 1)
        alert = matched[0]
        self.assertEqual(alert["direction"], "spike")
        self.assertGreater(alert["ewma_residual"], 0.0)
        self.assertGreater(alert["z_score"], 3.0)
        self.assertGreaterEqual(len(alert["detectors_triggered"]), 2)

    def test_pure_python_iforest_fallback(self):
        points = _make_30_day_revenue_series(anomaly_day_idx=22, multiplier=1.40)
        target_date = points[22]["date"]
        with patch.object(anomaly, "_isolation_forest_flags", side_effect=anomaly._fallback_iforest_flags):
            alerts = anomaly.detect_anomalies(points, metric_name="booked_cents")
        matched = [a for a in alerts if a["date"] == target_date]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["direction"], "spike")

    def test_scan_duckdb_metrics(self):
        points = _make_30_day_revenue_series(anomaly_day_idx=25, multiplier=0.65)
        target_date = points[25]["date"]
        with tempfile.TemporaryDirectory(prefix="faultline_anom_db_") as tmp:
            db_path = Path(tmp) / "metrics.duckdb"
            with duckdb.connect(str(db_path)) as conn:
                conn.execute("CREATE TABLE mart_daily_revenue (order_date DATE, booked_cents DOUBLE)")
                conn.executemany(
                    "INSERT INTO mart_daily_revenue VALUES (?, ?)",
                    [(p["date"], p["value"]) for p in points],
                )

            result = anomaly.scan_duckdb_metrics(
                db_path=db_path,
                table="mart_daily_revenue",
                date_col="order_date",
                metric_sqls={"booked_cents": "SUM(booked_cents)"},
            )
            self.assertEqual(result["table"], "mart_daily_revenue")
            self.assertIn("booked_cents", result["metrics"])
            self.assertEqual(len(result["metrics"]["booked_cents"]["points"]), 30)
            matched = [a for a in result["alerts"] if a["date"] == target_date]
            self.assertEqual(len(matched), 1)
            self.assertEqual(matched[0]["direction"], "drop")

            with self.assertRaises(ValueError):
                anomaly.scan_duckdb_metrics(
                    db_path=db_path,
                    table="mart_daily_revenue; DROP TABLE mart_daily_revenue",
                    date_col="order_date",
                    metric_sqls={"booked_cents": "SUM(booked_cents)"},
                )


class RCAGitFallbackTests(unittest.TestCase):
    def test_inspect_git_changes_returns_empty_for_temp_dir(self):
        with tempfile.TemporaryDirectory(prefix="faultline_nogit_") as tmp:
            self.assertEqual(rca.inspect_git_changes(tmp), [])


@unittest.skipUnless(HAS_DBT, "dbt CLI is required for multi-layer DAG RCA tests")
class MultiLayerRCATests(unittest.TestCase):
    def test_evaluate_rca_localization_five_for_five(self):
        summary = rca.evaluate_rca_localization()
        self.assertEqual(summary["total"], 5)
        self.assertEqual(summary["correct"], 5, msg=f"Failed cases: {summary['cases']}")
        self.assertEqual(summary["accuracy"], 1.0)

        by_fault = {c["fault"]: c for c in summary["cases"]}

        # int_fanout must localize int_order_payments, NOT mart_daily_revenue
        int_case = by_fault["int_fanout"]
        self.assertEqual(int_case["actual"]["culprit_node"], "int_order_payments")
        self.assertNotEqual(int_case["actual"]["culprit_node"], "mart_daily_revenue")
        self.assertEqual(int_case["actual"]["culprit_type"], "model")
        self.assertEqual(int_case["actual"]["recommended_action"], "repair")
        int_statuses = {n["id"]: n["status"] for n in int_case["dag_graph"]["nodes"]}
        self.assertEqual(int_statuses["int_order_payments"], "culprit")
        self.assertEqual(int_statuses["mart_daily_revenue"], "downstream_impacted")
        self.assertEqual(int_statuses["stg_orders"], "healthy")
        lineage_models = [entry["model"] for entry in int_case["column_lineage"]]
        self.assertEqual(
            lineage_models,
            ["mart_daily_revenue", "int_order_payments", "stg_orders", "raw_orders"],
        )

        # mart_refund_filter localizes mart_daily_revenue
        mart_case = by_fault["mart_refund_filter"]
        self.assertEqual(mart_case["actual"]["culprit_node"], "mart_daily_revenue")
        self.assertEqual(mart_case["actual"]["culprit_type"], "model")
        self.assertEqual(mart_case["actual"]["recommended_action"], "repair")

        # stg_soft_delete localizes stg_orders
        stg_case = by_fault["stg_soft_delete"]
        self.assertEqual(stg_case["actual"]["culprit_node"], "stg_orders")
        self.assertEqual(stg_case["actual"]["culprit_type"], "model")
        self.assertEqual(stg_case["actual"]["recommended_action"], "repair")

        # raw_source_duplicate localizes raw_orders with block_upstream
        raw_case = by_fault["raw_source_duplicate"]
        self.assertEqual(raw_case["actual"]["culprit_node"], "raw_orders")
        self.assertEqual(raw_case["actual"]["culprit_type"], "seed")
        self.assertEqual(raw_case["actual"]["recommended_action"], "block_upstream")
        raw_statuses = {n["id"]: n["status"] for n in raw_case["dag_graph"]["nodes"]}
        self.assertEqual(raw_statuses["raw_orders"], "source_corrupted")
        self.assertEqual(raw_statuses["mart_daily_revenue"], "downstream_impacted")

        # healthy returns no_change
        healthy_case = by_fault["healthy"]
        self.assertIsNone(healthy_case["actual"]["culprit_node"])
        self.assertEqual(healthy_case["actual"]["culprit_type"], "none")
        self.assertEqual(healthy_case["actual"]["recommended_action"], "no_change")


@unittest.skipUnless(HAS_DBT and HAS_MCP, "dbt CLI and mcp package are required for active tool and agent tests")
class AgentToolsAndWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="faultline_tools_fixture_")
        cls.fanout_dir = rca.build_multilayer_dag_project(Path(cls._tmp.name) / "fanout", fault="int_fanout")
        rca.run_dbt_build(cls.fanout_dir)

        cls.source_dup_dir = rca.build_multilayer_dag_project(
            Path(cls._tmp.name) / "source_dup", fault="raw_source_duplicate"
        )
        rca.run_dbt_build(cls.source_dup_dir)

        cls.healthy_dir = rca.build_multilayer_dag_project(Path(cls._tmp.name) / "healthy", fault="healthy")
        rca.run_dbt_build(cls.healthy_dir)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_query_duckdb_sample_safety_and_limit_cap(self):
        res = agent_tools.query_duckdb_sample(
            str(self.fanout_dir),
            "SELECT order_id, booked_cents FROM int_order_payments ORDER BY order_id",
            limit=50,
        )
        self.assertEqual(res["limit"], 20)
        self.assertLessEqual(res["row_count"], 20)
        self.assertGreater(res["row_count"], 0)
        self.assertEqual(res["columns"], ["order_id", "booked_cents"])

        unsafe_queries = [
            "DROP TABLE raw_orders",
            "DELETE FROM raw_orders WHERE order_id = 1",
            "COPY raw_orders TO 'out.csv'",
            "ATTACH 'other.duckdb' AS other",
            "SELECT * FROM raw_orders; SELECT * FROM raw_payments",
            "UPDATE raw_orders SET order_cents = 0",
            "INSERT INTO raw_orders VALUES (99, '2025-01-01', 'web', 100, NULL)",
        ]
        for bad_sql in unsafe_queries:
            with self.assertRaises(ValueError, msg=f"Should reject: {bad_sql}"):
                agent_tools.query_duckdb_sample(str(self.fanout_dir), bad_sql)

    def test_query_duckdb_sample_rejects_introspection(self):
        for sql in (
            "SELECT * FROM duckdb_tables()",
            "SELECT current_setting('enable_external_access')",
            "SELECT * FROM glob('*')",
            "SELECT getenv('USER')",
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "Disallowed SQL function"):
                agent_tools.query_duckdb_sample(str(self.fanout_dir), sql)

    def test_profile_join_cardinality_detects_exact_fanout_ratio(self):
        profile = agent_tools.profile_join_cardinality(
            str(self.fanout_dir),
            left_table="stg_orders",
            right_table="stg_payments",
            join_key="order_id",
        )
        # 6 active orders in stg_orders, 8 payments in stg_payments across 5 orders
        # (orders 1, 2, 7 have 2 payments each; order 3, 5 have 1; order 4 has 0 -> 9 joined rows)
        self.assertEqual(profile["left_rows"], 6)
        self.assertEqual(profile["left_distinct_keys"], 6)
        self.assertEqual(profile["right_rows"], 8)
        self.assertEqual(profile["right_distinct_keys"], 5)
        self.assertEqual(profile["joined_rows"], 9)
        self.assertAlmostEqual(profile["fanout_multiplier"], 1.5, places=4)
        self.assertEqual(profile["unmatched_left_keys"], 1)
        self.assertEqual(profile["cardinality"], "1:many")

        with self.assertRaises(ValueError):
            agent_tools.profile_join_cardinality(
                str(self.fanout_dir), "stg_orders; DROP TABLE stg_orders", "stg_payments", "order_id"
            )

    def test_run_dbt_sandbox_verifies_fix_without_mutating_project(self):
        before_hashes = _snapshot_tree_hashes(self.fanout_dir)

        fixed_int_sql = """
        WITH payments_by_order AS (
            SELECT
                order_id,
                SUM(amount_cents) AS paid_cents,
                COUNT(*) AS payment_events
            FROM stg_payments
            GROUP BY order_id
        )
        SELECT
            o.order_id,
            o.order_date,
            o.channel,
            o.order_cents AS booked_cents,
            COALESCE(p.paid_cents, 0) AS paid_cents,
            COALESCE(p.payment_events, 0) AS payment_events
        FROM stg_orders o
        LEFT JOIN payments_by_order p ON o.order_id = p.order_id
        """
        result = agent_tools.run_dbt_sandbox(str(self.fanout_dir), "int_order_payments", fixed_int_sql)
        self.assertTrue(result["passed"], msg=result)
        self.assertEqual(result["failed_tests"], [])
        self.assertEqual(result["warned_tests"], [])
        self.assertIn("{{ ref('stg_orders') }}", result["validated_sql"])
        self.assertIn("{{ ref('stg_payments') }}", result["validated_sql"])

        after_hashes = _snapshot_tree_hashes(self.fanout_dir)
        self.assertEqual(before_hashes, after_hashes, "run_dbt_sandbox must not mutate project_dir")

        with self.assertRaises(ValueError):
            agent_tools.run_dbt_sandbox(str(self.fanout_dir), "int_order_payments", "DROP TABLE stg_orders")

    def test_run_rca_agent_repairs_int_fanout_and_blocks_source_duplicate(self):
        fixed_int_sql = """
        WITH payments_by_order AS (
            SELECT
                order_id,
                SUM(amount_cents) AS paid_cents,
                COUNT(*) AS payment_events
            FROM stg_payments
            GROUP BY order_id
        )
        SELECT
            o.order_id,
            o.order_date,
            o.channel,
            o.order_cents AS booked_cents,
            COALESCE(p.paid_cents, 0) AS paid_cents,
            COALESCE(p.payment_events, 0) AS payment_events
        FROM stg_orders o
        LEFT JOIN payments_by_order p ON o.order_id = p.order_id
        """

        stub_propose = MagicMock(return_value={"sql": fixed_int_sql})
        report = agent_tools.run_rca_agent(self.fanout_dir, stub_propose)
        self.assertEqual(report["status"], "review")
        self.assertEqual(report["culprit_node"], "int_order_payments")
        self.assertEqual(report["llm_calls"], 1)
        self.assertEqual(stub_propose.call_count, 1)
        self.assertTrue(report["sandbox_result"]["passed"])
        self.assertIn("int_order_payments.sql", report["patch"])
        self.assertTrue(report["join_profiles"])
        self.assertAlmostEqual(report["join_profiles"][0]["fanout_multiplier"], 1.5, places=4)

        # Verify propose_fn received localized culprit context
        ctx = stub_propose.call_args[0][0]
        self.assertEqual(ctx["culprit_node"], "int_order_payments")

        # raw_source_duplicate must block with 0 proposal calls
        blocked_propose = MagicMock(side_effect=AssertionError("Must not call propose_fn on source corruption"))
        blocked_report = agent_tools.run_rca_agent(self.source_dup_dir, blocked_propose)
        self.assertEqual(blocked_report["status"], "blocked")
        self.assertEqual(blocked_report["culprit_node"], "raw_orders")
        self.assertEqual(blocked_report["llm_calls"], 0)
        self.assertEqual(blocked_propose.call_count, 0)

        # healthy must return no_change with 0 proposal calls
        healthy_propose = MagicMock(side_effect=AssertionError("Must not call propose_fn when healthy"))
        healthy_report = agent_tools.run_rca_agent(self.healthy_dir, healthy_propose)
        self.assertEqual(healthy_report["status"], "no_change")
        self.assertIsNone(healthy_report["culprit_node"])
        self.assertEqual(healthy_report["llm_calls"], 0)
        self.assertEqual(healthy_propose.call_count, 0)

    def test_mcp_stdio_exposes_all_five_tools(self):
        fanout_dir_str = str(self.fanout_dir)

        async def _verify_mcp():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "faultline.agents.tools"],
                env=dict(os.environ, PYTHONPATH=PYTHONPATH),
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    names = {t.name for t in listed.tools}
                    expected = {
                        "get_dag_lineage",
                        "query_duckdb_sample",
                        "inspect_git_history",
                        "profile_join_cardinality",
                        "run_dbt_sandbox",
                    }
                    self.assertEqual(names, expected)

                    card = await session.call_tool(
                        "profile_join_cardinality",
                        {
                            "project_dir": fanout_dir_str,
                            "left_table": "stg_orders",
                            "right_table": "stg_payments",
                            "join_key": "order_id",
                        },
                    )
                    self.assertFalse(card.isError, msg=card.content)
                    self.assertAlmostEqual(card.structuredContent["fanout_multiplier"], 1.5, places=4)

        asyncio.run(_verify_mcp())


if __name__ == "__main__":
    unittest.main()
