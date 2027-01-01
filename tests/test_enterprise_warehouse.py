"""Warehouse contracts, including isolated end-to-end dbt builds when installed."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

import duckdb

from faultline.evaluation.warehouse_scale import FAULTS, PROJECT, RAW_TABLES, generate_warehouse_data, inject_fault


class WarehouseDataTests(unittest.TestCase):
    def test_scale_and_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lab.duckdb"
            start = time.perf_counter()
            counts = generate_warehouse_data(path)
            elapsed = time.perf_counter() - start
            self.assertLess(elapsed, 5)
            with duckdb.connect(str(path), read_only=True) as db:
                observed = {t: db.execute(f"select count(*) from {t}").fetchone()[0] for t in RAW_TABLES}
                self.assertEqual(observed, counts)
                self.assertEqual(observed["raw_orders"], 100_000)
                self.assertGreaterEqual(sum(observed.values()), 350_000)
                for query in (
                    "select 1 from raw_orders where deleted_at is not null",
                    "select 1 from raw_payments where amount_cents < 0",
                    "select order_id from raw_payments where payment_type = 'capture' "
                    "group by order_id having count(*) > 1",
                    "select 1 from raw_orders join raw_shipments using (order_id) where shipped_date > order_date",
                    "select 1 from raw_orders join raw_payments using (order_id) where settled_date > order_date",
                ):
                    self.assertIsNotNone(db.execute(query + " limit 1").fetchone(), query)

    def test_seed_reproducibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lab.duckdb"

            def fingerprint(seed):
                generate_warehouse_data(path, 500, seed=seed)
                with duckdb.connect(str(path), read_only=True) as db:
                    return [db.execute(f"select bit_xor(hash(t)) from {t} t").fetchone() for t in RAW_TABLES]

            baseline = fingerprint(42)
            self.assertEqual(baseline, fingerprint(42))
            self.assertNotEqual(baseline, fingerprint(43))

    def test_holdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lab.duckdb"
            generate_warehouse_data(path, 5_000)
            with duckdb.connect(str(path), read_only=True) as db:
                end = db.execute("select max(order_date) from raw_orders").fetchone()[0]
            generate_warehouse_data(path, 5_000, holdout=True)
            with duckdb.connect(str(path), read_only=True) as db:
                start, whale = db.execute("select min(order_date), max(order_cents) from raw_orders").fetchone()
                self.assertGreater(start, end)
                self.assertGreater(whale, 1_000_000)
                self.assertIsNotNone(db.execute("""
                    select channel from raw_orders left join raw_payments using (order_id)
                    where deleted_at is null group by channel having count(payment_id) = 0
                """).fetchone())
                self.assertIsNotNone(db.execute("""
                    select customer_id from raw_customers_scd group by customer_id
                    having count(*) = 4 and count(*) filter (where is_current) = 1
                """).fetchone())
                self.assertIsNotNone(db.execute("""
                    select item_id from raw_order_items group by item_id
                    having count(*) = 3 and count(distinct ingestion_id) = 3
                """).fetchone())

    def test_project_layout(self):
        models = PROJECT / "models"
        self.assertEqual(len(list(models.rglob("*.sql"))), 16)
        for layer, count in (("staging", 5), ("intermediate", 5), ("marts", 6)):
            self.assertEqual(len(list((models / layer).glob("*.sql"))), count)
        self.assertEqual({p.stem for p in (PROJECT / "macros").rglob("*.sql")},
                         {"cents_to_dollars", "safe_divide", "dedup_latest"})
        for name in ("intermediate/int_daily_incremental_events.sql", "marts/mart_incremental_gmv.sql"):
            sql = (models / name).read_text(encoding="utf-8")
            self.assertIn("is_incremental()", sql)
            self.assertIn("materialized='incremental'", sql)
            self.assertIn("unique_key=", sql)


@unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
class WarehouseBuildTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = shutil.copytree(PROJECT, Path(tmp.name) / "project")
        self.path = self.project / "lab.duckdb"

    def build(self, expected_failure=None):
        proc = subprocess.run(
            ["dbt", "build", "--profiles-dir", ".", "--quiet", "--no-use-colors"],
            cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=180,
            env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        )
        artifact = self.project / "target" / "run_results.json"
        self.assertTrue(artifact.exists(), proc.stdout)
        results = json.loads(artifact.read_text(encoding="utf-8"))["results"]
        failures = [r["unique_id"] for r in results if r["status"] == "fail"]
        errors = [r["message"] for r in results if r["status"] == "error"]
        self.assertFalse(errors, proc.stdout)
        if expected_failure:
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertTrue(any(expected_failure in name for name in failures), (failures, proc.stdout))
            return
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(sum(r["status"] == "success" for r in results), 16)
        self.assertTrue(all(r["status"] in ("pass", "success") for r in results), proc.stdout)
        passed = {r["unique_id"].split(".")[2] for r in results if r["status"] == "pass"}
        self.assertTrue({p.stem for p in (PROJECT / "tests").glob("*.sql")} <= passed)

    def snapshot(self):
        with duckdb.connect(str(self.path), read_only=True) as db:
            events = db.execute("select * from int_daily_incremental_events order by item_id").fetchall()
            daily = dict(db.execute("select event_date, gmv_cents from mart_incremental_gmv").fetchall())
            return events, daily

    def test_healthy_and_incremental_backfill(self):
        from faultline.analysis.anomaly import scan_duckdb_metrics

        generate_warehouse_data(self.path, 4_000)
        self.build()
        scan = scan_duckdb_metrics(self.path, "mart_daily_kpis", "order_date",
                                   {"booked": "sum(booked_cents)", "paid": "sum(paid_cents)"})
        self.assertEqual(len(scan["metrics"]["booked"]["points"]), 31)
        before_events, expected = self.snapshot()
        # A late price correction arrives outside the business-date lookback.
        with duckdb.connect(str(self.path)) as db:
            order_id, day = db.execute("""
                select order_id, order_date from raw_orders where deleted_at is null
                order by order_date, order_id limit 1
            """).fetchone()
            db.execute("update raw_orders set order_cents = order_cents + 123 where order_id = ?", [order_id])
            db.execute("""
                insert into raw_order_items
                select * replace (item_id * 10 + 9 as ingestion_id, 9 as batch_id,
                                  amount_cents + 123 as amount_cents,
                                  timestamp '2025-02-10' as ingested_at)
                from raw_order_items where order_id = ? order by item_id, batch_id desc limit 1
            """, [order_id])
        expected[day] += 123
        self.build()
        after_events, after = self.snapshot()
        self.assertEqual(len(before_events), len(after_events))
        self.assertEqual(expected, after)
        self.build()
        self.assertEqual((after_events, after), self.snapshot())

    def test_healthy_holdout(self):
        generate_warehouse_data(self.path, 4_000, holdout=True)
        self.build()
        with duckdb.connect(str(self.path), read_only=True) as db:
            self.assertEqual(db.execute(
                "select paid_cents from mart_channel_revenue where channel = 'invoice'"
            ).fetchone(), (0,))

    def test_faults_trigger_data_tests(self):
        expected = {
            "int_payment_fanout": "paid_totals_reconcile",
            "scd2_missing_current": "unique_int_customer_current_customer_id",
            "incremental_watermark_drift": "incremental_gmv_reconcile",
            "mart_margin_unweighted": "margin_weighted_reconcile",
            "upstream_pk_corruption": "source_unique_raw_raw_orders_order_id",
        }
        self.assertEqual(set(expected), set(FAULTS))
        for fault, test in expected.items():
            with self.subTest(fault=fault):
                self.project = shutil.copytree(PROJECT, self.project.parent / fault)
                self.path = self.project / "lab.duckdb"
                generate_warehouse_data(self.path, 4_000)
                inject_fault(self.project, fault)
                self.build(expected_failure=test)


if __name__ == "__main__":
    unittest.main()
