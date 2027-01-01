"""Unit tests and optional dbt integration test for blast_radius.py."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile
import unittest

import duckdb

from faultline.analysis import blast_radius
from faultline.analysis import enterprise_rca
from faultline.analysis import rca
from faultline.evaluation import warehouse_scale

REPORT_PATH = Path(__file__).resolve().parents[1] / "examples" / "blast-radius-report.json"
EXPECTED_CULPRITS = {
    "int_payment_fanout": "int_order_payments",
    "scd2_missing_current": "int_customer_current",
    "incremental_watermark_drift": "int_daily_incremental_events",
    "mart_margin_unweighted": "mart_margin_analytics",
}
PATH_LEAK_RE = re.compile(
    r"(?:[A-Za-z]:\\Users|[A-Za-z]:/Users|AppData|Temp\\|/Users/|/home/)",
    re.IGNORECASE,
)


def _create_fixture_dbs(root: Path) -> tuple[Path, Path, dict]:
    broken_dir = root / "broken_proj"
    fixed_dir = root / "fixed_proj"
    broken_dir.mkdir()
    fixed_dir.mkdir()
    broken_tmp = broken_dir / "lab.duckdb"
    fixed_tmp = fixed_dir / "lab.duckdb"
    broken = root / "broken.duckdb"
    fixed = root / "fixed.duckdb"

    # Build views inside files named lab.duckdb so they bind catalog "lab", then rename to
    # broken.duckdb / fixed.duckdb to verify single-DB attach-as-lab and detach sequencing.
    with duckdb.connect(str(broken_tmp)) as db:
        db.execute("""
            CREATE TABLE raw_orders (
                order_id BIGINT,
                customer_id BIGINT,
                order_date DATE,
                is_active BOOLEAN,
                sku INTEGER,
                channel VARCHAR,
                order_cents BIGINT
            );
            INSERT INTO raw_orders VALUES
                (1, 10, DATE '2025-01-01', true, 101, 'web', 1000),
                (2, 20, DATE '2025-01-01', true, 102, 'mobile', 2000);
            CREATE VIEW stg_orders AS
                SELECT order_id, customer_id, order_date, is_active, sku, channel, order_cents
                FROM lab.main.raw_orders;
            CREATE TABLE int_payments AS
                SELECT 1::BIGINT AS order_id, 500::BIGINT AS paid_cents, 0::BIGINT AS bonus_cents
                UNION ALL
                SELECT 1::BIGINT, 500::BIGINT, 0::BIGINT
                UNION ALL
                SELECT 2::BIGINT, 2000::BIGINT, 0::BIGINT;
            CREATE TABLE mart_revenue AS
                SELECT 'web'::VARCHAR AS channel, 1500::BIGINT AS paid_cents, 0.5::DOUBLE AS margin_rate
                UNION ALL
                SELECT 'mobile'::VARCHAR, 2000::BIGINT, 0.4::DOUBLE;
            CREATE TABLE mart_clean AS
                SELECT 1::BIGINT AS order_id, 100::BIGINT AS metric_val;
            CREATE TABLE mart_lateral AS
                SELECT 1::BIGINT AS order_id, 999::BIGINT AS side_cents;
            CREATE TABLE mart_empty (
                order_id BIGINT,
                amount_cents BIGINT
            );
        """)
    broken_tmp.rename(broken)

    with duckdb.connect(str(fixed_tmp)) as db:
        db.execute("""
            CREATE TABLE raw_orders (
                order_id BIGINT,
                customer_id BIGINT,
                order_date DATE,
                is_active BOOLEAN,
                sku INTEGER,
                channel VARCHAR,
                order_cents BIGINT
            );
            INSERT INTO raw_orders VALUES
                (1, 10, DATE '2025-01-01', true, 101, 'web', 1000),
                (2, 20, DATE '2025-01-01', true, 102, 'mobile', 2000);
            CREATE VIEW stg_orders AS
                SELECT order_id, customer_id, order_date, is_active, sku, channel, order_cents
                FROM lab.main.raw_orders;
            CREATE TABLE int_payments AS
                SELECT 1::BIGINT AS order_id, 1000::BIGINT AS paid_cents, 50::BIGINT AS bonus_cents
                UNION ALL
                SELECT 2::BIGINT, 2000::BIGINT, 0::BIGINT;
            CREATE TABLE mart_revenue AS
                SELECT 'web'::VARCHAR AS channel, 1000::BIGINT AS paid_cents, 0.6::DOUBLE AS margin_rate
                UNION ALL
                SELECT 'mobile'::VARCHAR, 2000::BIGINT, 0.4::DOUBLE;
            CREATE TABLE mart_clean AS
                SELECT 1::BIGINT AS order_id, 100::BIGINT AS metric_val;
            CREATE TABLE mart_lateral AS
                SELECT 1::BIGINT AS order_id, 1000::BIGINT AS side_cents;
            CREATE TABLE mart_empty (
                order_id BIGINT,
                amount_cents BIGINT
            );
        """)
    fixed_tmp.rename(fixed)

    dag = {
        "nodes": [
            {"name": "stg_orders", "layer": "staging", "resource_type": "model", "depends_on": []},
            {"name": "int_payments", "layer": "intermediate", "resource_type": "model", "depends_on": ["stg_orders"]},
            {"name": "mart_revenue", "layer": "mart", "resource_type": "model", "depends_on": ["int_payments"]},
            {"name": "mart_clean", "layer": "mart", "resource_type": "model", "depends_on": ["stg_orders"]},
            {"name": "mart_lateral", "layer": "mart", "resource_type": "model", "depends_on": ["stg_orders"]},
            {"name": "mart_empty", "layer": "mart", "resource_type": "model", "depends_on": ["stg_orders"]},
        ],
        "edges": [
            {"source": "stg_orders", "target": "int_payments"},
            {"source": "int_payments", "target": "mart_revenue"},
            {"source": "stg_orders", "target": "mart_clean"},
            {"source": "stg_orders", "target": "mart_lateral"},
            {"source": "stg_orders", "target": "mart_empty"},
        ],
    }
    return broken, fixed, dag


class BlastRadiusUnitTests(unittest.TestCase):
    def test_classifications_kpis_multiset_and_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken, fixed, dag = _create_fixture_dbs(Path(tmp))
            report = blast_radius.compute_blast_radius(broken, fixed, dag, "int_payments")

        by_name = {m["name"]: m for m in report["models"]}
        self.assertEqual(
            [m["name"] for m in report["models"]],
            ["stg_orders", "int_payments", "mart_revenue", "mart_clean", "mart_lateral", "mart_empty"],
        )
        self.assertEqual(by_name["stg_orders"]["classification"], "unaffected_clean")
        self.assertEqual(by_name["int_payments"]["classification"], "culprit_repaired")
        self.assertEqual(by_name["mart_revenue"]["classification"], "downstream_corrected")
        self.assertEqual(by_name["mart_clean"]["classification"], "unaffected_clean")
        self.assertEqual(by_name["mart_lateral"]["classification"], "unexpected_regression")
        self.assertEqual(by_name["mart_empty"]["classification"], "unaffected_clean")

        # Symmetric multiset diff: 2 broken rows != 1 fixed row for order_id=1 -> 3 diff rows.
        self.assertEqual(by_name["int_payments"]["rows_before"], 3)
        self.assertEqual(by_name["int_payments"]["rows_after"], 2)
        self.assertEqual(by_name["int_payments"]["row_delta"], -1)
        self.assertEqual(by_name["int_payments"]["rows_changed"], 3)

        # Value change with identical row count on downstream and lateral models.
        self.assertEqual(by_name["mart_revenue"]["row_delta"], 0)
        self.assertEqual(by_name["mart_revenue"]["rows_changed"], 2)
        self.assertEqual(by_name["mart_lateral"]["rows_changed"], 2)

        # ID/key/date/bool/sku columns skipped cleanly; numeric KPIs preserved.
        self.assertEqual(set(by_name["stg_orders"]["kpi_deltas"]), {"order_cents"})
        self.assertEqual(by_name["int_payments"]["kpi_deltas"]["paid_cents"], {
            "sum_before": 3000,
            "sum_after": 3000,
            "delta": 0,
            "pct_change": 0.0,
        })
        self.assertEqual(by_name["int_payments"]["kpi_deltas"]["bonus_cents"], {
            "sum_before": 0,
            "sum_after": 50,
            "delta": 50,
            "pct_change": None,
        })
        self.assertEqual(by_name["mart_revenue"]["kpi_deltas"]["paid_cents"], {
            "sum_before": 3500,
            "sum_after": 3000,
            "delta": -500,
            "pct_change": -14.2857,
        })
        self.assertAlmostEqual(by_name["mart_revenue"]["kpi_deltas"]["margin_rate"]["delta"], 0.1, places=6)

        # Empty table scan bytes = 0.
        self.assertEqual(by_name["mart_empty"]["estimated_scan_bytes"], 0)
        self.assertEqual(by_name["mart_empty"]["estimated_bq_cost_usd"], 0.0)

        summary = report["summary"]
        self.assertEqual(summary["culprit_repaired"], 1)
        self.assertEqual(summary["downstream_corrected"], 1)
        self.assertEqual(summary["unaffected_clean"], 3)
        self.assertEqual(summary["unexpected_regressions"], 1)
        self.assertEqual(summary["bigquery_price_usd_per_tb"], 6.25)

        expected_backfill_bytes = (
            by_name["int_payments"]["estimated_scan_bytes"]
            + by_name["mart_revenue"]["estimated_scan_bytes"]
        )
        self.assertEqual(summary["estimated_backfill_scan_bytes"], expected_backfill_bytes)
        self.assertEqual(
            summary["estimated_backfill_bq_cost_usd"],
            round((expected_backfill_bytes / 1e12) * 6.25, 10),
        )
        self.assertEqual(summary["selected_backfill_models"], 2)

        # Markdown reflects FAIL state when unexpected regressions exist.
        md = blast_radius.format_blast_radius_markdown(report)
        self.assertIn("`int_payments`", md)
        self.assertIn("FAIL — 1 unexpected regression(s)", md)
        self.assertIn("culprit_repaired", md)
        self.assertIn("downstream_corrected", md)
        self.assertIn("unexpected_regression", md)
        self.assertIn("unaffected_clean", md)
        self.assertIn("paid_cents", md)
        self.assertIn("$6.25/TB", md)

    def test_clean_isolation_markdown_and_schema_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "b.duckdb"
            fixed = root / "f.duckdb"
            with duckdb.connect(str(broken)) as db:
                db.execute("CREATE TABLE m1 AS SELECT 1::BIGINT AS order_id, 10::BIGINT AS amount_cents")
                db.execute("CREATE TABLE m2 AS SELECT 1::BIGINT AS order_id, 5::BIGINT AS amt")
            with duckdb.connect(str(fixed)) as db:
                db.execute("CREATE TABLE m1 AS SELECT 1::BIGINT AS order_id, 20::BIGINT AS amount_cents, 1::BIGINT AS extra_cents")
                db.execute("CREATE TABLE m2 AS SELECT 1::BIGINT AS order_id, 5::BIGINT AS amt")
            dag = {
                "nodes": [
                    {"name": "m1", "depends_on": []},
                    {"name": "m2", "depends_on": ["m1"]},
                ],
                "edges": [{"source": "m1", "target": "m2"}],
            }
            report = blast_radius.compute_blast_radius(broken, fixed, dag, "m1")

        self.assertEqual(report["summary"]["unexpected_regressions"], 0)
        self.assertTrue(report["models"][0]["schema_changed"])
        self.assertTrue(report["models"][0]["changed"])
        self.assertEqual(report["models"][0]["classification"], "culprit_repaired")
        self.assertEqual(report["models"][1]["classification"], "unaffected_clean")
        md = blast_radius.format_blast_radius_markdown(report)
        self.assertIn("PASS — 0 unexpected regressions", md)

    def test_missing_model_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            broken, fixed, dag = _create_fixture_dbs(Path(tmp))
            dag["nodes"].append({"name": "nonexistent_model", "depends_on": []})
            with self.assertRaises(ValueError):
                blast_radius.compute_blast_radius(broken, fixed, dag, "int_payments")

    def test_cli_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "offline.json"
            rc = blast_radius.main(["--offline", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            loaded = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["models_count"], 16)
            self.assertEqual(loaded["total_faults"], 4)


class RecordedReportTests(unittest.TestCase):
    def setUp(self):
        self.raw_text = REPORT_PATH.read_text(encoding="utf-8")
        self.report = json.loads(self.raw_text)

    def test_schema_and_zero_regressions(self):
        report = self.report
        self.assertEqual(report["models_count"], 16)
        self.assertEqual(report["orders"], 5000)
        self.assertEqual(report["total_faults"], 4)
        self.assertEqual(report["total_unexpected_regressions"], 0)
        self.assertTrue(report["all_clean_isolation"])
        self.assertCountEqual([c["fault"] for c in report["cases"]], EXPECTED_CULPRITS.keys())

        for case in report["cases"]:
            with self.subTest(fault=case["fault"]):
                self.assertEqual(case["culprit_node"], EXPECTED_CULPRITS[case["fault"]])
                br = case["report"]
                summary = br["summary"]
                self.assertEqual(br["models_count"], 16)
                self.assertEqual(len(br["models"]), 16)
                self.assertEqual(summary["culprit_repaired"], 1)
                self.assertEqual(summary["unexpected_regressions"], 0)
                self.assertEqual(
                    summary["culprit_repaired"]
                    + summary["downstream_corrected"]
                    + summary["unaffected_clean"]
                    + summary["unexpected_regressions"],
                    16,
                )
                self.assertEqual(summary["bigquery_price_usd_per_tb"], 6.25)
                self.assertGreaterEqual(summary["estimated_backfill_scan_bytes"], 0)
                self.assertGreaterEqual(summary["estimated_backfill_bq_cost_usd"], 0.0)
                self.assertGreater(summary["total_rows_changed"], 0)
                self.assertGreaterEqual(len(case["failing_tests"]), 1)

                # Confirm markdown formatter works on recorded data.
                md = blast_radius.format_blast_radius_markdown(br)
                self.assertIn("PASS — 0 unexpected regressions", md)
                self.assertIn(case["culprit_node"], md)

    def test_no_local_path_leaks(self):
        self.assertIsNone(PATH_LEAK_RE.search(self.raw_text))


class BlastRadiusIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
    def test_live_payment_fanout_blast_radius(self):
        with tempfile.TemporaryDirectory(prefix="test_br_") as tmp:
            root = Path(tmp)
            baseline = shutil.copytree(
                warehouse_scale.PROJECT,
                root / "baseline",
                ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
            )
            broken = shutil.copytree(
                warehouse_scale.PROJECT,
                root / "broken",
                ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
            )
            warehouse_scale.generate_warehouse_data(baseline / "lab.duckdb", 500)
            warehouse_scale.generate_warehouse_data(broken / "lab.duckdb", 500)
            warehouse_scale.inject_fault(broken, "int_payment_fanout")

            base_build = rca.run_dbt_build(baseline)
            base_dag = enterprise_rca._read_dag(baseline, base_build.returncode)
            self.assertEqual(base_build.returncode, 0)

            fault_build = rca.run_dbt_build(broken)
            enterprise_rca._read_dag(broken, fault_build.returncode)
            self.assertNotEqual(fault_build.returncode, 0)

            report = blast_radius.compute_blast_radius(
                broken_db=broken / "lab.duckdb",
                fixed_db=baseline / "lab.duckdb",
                dag=base_dag,
                culprit_node="int_order_payments",
            )

        self.assertEqual(report["models_count"], 16)
        self.assertEqual(report["summary"]["culprit_repaired"], 1)
        self.assertEqual(report["summary"]["downstream_corrected"], 3)
        self.assertEqual(report["summary"]["unaffected_clean"], 12)
        self.assertEqual(report["summary"]["unexpected_regressions"], 0)
        by_name = {m["name"]: m for m in report["models"]}
        self.assertEqual(by_name["int_order_payments"]["classification"], "culprit_repaired")
        for mart in ("mart_channel_revenue", "mart_customer_ltv", "mart_daily_kpis"):
            self.assertEqual(by_name[mart]["classification"], "downstream_corrected")


if __name__ == "__main__":
    unittest.main()
