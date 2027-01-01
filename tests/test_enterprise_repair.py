"""Unit and optional dbt+worktree integration tests for enterprise_repair.py."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import duckdb

from faultline.repair import enterprise as enterprise_repair
from faultline.evaluation import warehouse_scale

ROOT = Path(__file__).resolve().parents[1]
RECORDED = ROOT / "examples" / "enterprise-repair-benchmark.json"

ORACLE_SQL = {
    "int_order_payments": """
        select
            p.order_id,
            count(*) filter (where p.payment_type = 'capture') as installments,
            sum(case when p.payment_type = 'refund' then p.amount_cents else 0 end) as refund_cents,
            sum(p.amount_cents) as paid_cents,
            max(p.settled_date) as last_settled_date
        from stg_payments p
        group by p.order_id
    """,
    "int_daily_incremental_events": """
        select item_id, order_id, event_date, amount_cents, ingested_at
        from stg_order_items
    """,
}


class ValidationUnitTests(unittest.TestCase):
    def test_accepts_filter_where_and_rewrites_ref(self):
        orig = (warehouse_scale.PROJECT / "models/intermediate/int_order_payments.sql").read_text(encoding="utf-8")
        out = enterprise_repair.validate_enterprise_sql(
            warehouse_scale.PROJECT, "int_order_payments", ORACLE_SQL["int_order_payments"], orig
        )
        self.assertIn("{{ ref('stg_payments') }}", out)
        self.assertIn("FILTER", out.upper())
        self.assertNotIn(";", out)

    def test_preserves_incremental_envelope_and_config(self):
        orig = (warehouse_scale.PROJECT / "models/intermediate/int_daily_incremental_events.sql").read_text(
            encoding="utf-8"
        )
        out = enterprise_repair.validate_enterprise_sql(
            warehouse_scale.PROJECT,
            "int_daily_incremental_events",
            ORACLE_SQL["int_daily_incremental_events"],
            orig,
        )
        self.assertTrue(out.startswith("{{ config("))
        self.assertIn("{% if is_incremental() %}", out)
        self.assertIn("{% endif %}", out)
        self.assertIn("{{ ref('stg_order_items') }}", out)

    def test_rejects_missing_incremental_column(self):
        orig = (warehouse_scale.PROJECT / "models/intermediate/int_daily_incremental_events.sql").read_text(
            encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            enterprise_repair.validate_enterprise_sql(
                warehouse_scale.PROJECT,
                "int_daily_incremental_events",
                "select item_id, order_id, event_date, amount_cents from stg_order_items",
                orig,
            )

    def test_rejects_unsafe_sql_and_jinja(self):
        bad_queries = [
            "select * from duckdb_tables()",
            "select * from read_parquet('x.parquet')",
            "select * from stg_orders; drop table stg_orders",
            "select {{ 7 * 7 }} from stg_orders",
            "select * from unknown_table",
            "select * from stg_orders limit 5",
        ]
        for query in bad_queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                enterprise_repair.validate_enterprise_sql(
                    warehouse_scale.PROJECT, "int_customer_current", query, ""
                )

    def test_init_repo_preserves_template(self):
        template_model = warehouse_scale.PROJECT / "models/intermediate/int_order_payments.sql"
        before = template_model.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            repo = enterprise_repair.init_enterprise_git_repo(Path(tmp) / "repo", fault="int_payment_fanout")
            self.assertIn("stg_order_items", (repo / "models/intermediate/int_order_payments.sql").read_text())
            status = subprocess.run(["git", "-C", str(repo), "status", "--short"], capture_output=True, text=True)
            self.assertEqual(status.stdout.strip(), "")
        self.assertEqual(template_model.read_bytes(), before)

    @unittest.skipUnless(RECORDED.is_file(), "examples/enterprise-repair-benchmark.json not generated yet")
    def test_recorded_benchmark_schema_and_path_hygiene(self):
        text = RECORDED.read_text(encoding="utf-8")
        for forbidden in ("C:\\Users", "C:/Users", "AppData", "Temp\\"):
            self.assertNotIn(forbidden, text)
        data = json.loads(text)
        self.assertEqual(data["models_count"], 16)
        self.assertGreaterEqual(len(data["runs"]), 1)
        for run in data["runs"]:
            self.assertEqual(run["summary"]["cases_total"], 6)
            self.assertEqual(len(run["cases"]), 6)


@unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
class EnterpriseRepairIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ent_repair_base_")
        base_proj = Path(cls._tmp.name) / "baseline"
        shutil.copytree(
            warehouse_scale.PROJECT,
            base_proj,
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
        )
        warehouse_scale.generate_warehouse_data(base_proj / "lab.duckdb", 500, holdout=False, seed=42)
        res = enterprise_repair._run_dbt_build(base_proj, full_refresh=True)
        if res.returncode:
            cls._tmp.cleanup()
            raise RuntimeError(f"Healthy baseline failed: {res.stdout or res.stderr}")
        cls.baseline_db = base_proj / "lab.duckdb"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _branches(self, repo: Path) -> list[str]:
        proc = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", "faultline/*"],
            capture_output=True, text=True, check=True,
        )
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def test_worktree_repairs_fanout_and_incremental(self):
        for fault, model in [
            ("int_payment_fanout", "int_order_payments"),
            ("incremental_watermark_drift", "int_daily_incremental_events"),
        ]:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                repo = enterprise_repair.init_enterprise_git_repo(Path(tmp) / fault, fault=fault)
                head_before = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
                ).stdout.strip()
                report = enterprise_repair.run_enterprise_repair(
                    repo,
                    orders=500,
                    baseline_db_path=self.baseline_db,
                    propose_fn=lambda _ctx, sql=ORACLE_SQL[model]: {"sql": sql, "prompt_tokens": 100, "tokens": 40},
                    dry_run=True,
                    fault_label=fault,
                )
                self.assertEqual(report["status"], "review", report.get("error"))
                self.assertEqual(report["culprit_node"], model)
                self.assertTrue(report["worktree_opened"])
                self.assertTrue(report["primary_passed"])
                self.assertTrue(report["holdout_passed"])
                if fault == "incremental_watermark_drift":
                    self.assertTrue(report["incremental_passed"])
                self.assertIn("```diff", report["pr_body"])
                self.assertIn(f"models/intermediate/{model}.sql", report["git_diff"])
                self.assertEqual(self._branches(repo), [])
                status = subprocess.run(
                    ["git", "-C", str(repo), "status", "--short"], capture_output=True, text=True, check=True
                ).stdout.strip()
                self.assertEqual(status, "")
                head_after = subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
                ).stdout.strip()
                self.assertEqual(head_before, head_after)

    def test_controls_short_circuit_without_worktree_or_llm(self):
        for fault, expected_status in [("healthy", "no_change"), ("upstream_pk_corruption", "blocked")]:
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                repo = enterprise_repair.init_enterprise_git_repo(Path(tmp) / fault, fault=fault)

                def _db_setup(db_path: Path, f: str = fault) -> None:
                    warehouse_scale.generate_warehouse_data(db_path, 500, holdout=False, seed=42)
                    if f == "upstream_pk_corruption":
                        with duckdb.connect(str(db_path)) as conn:
                            conn.execute(
                                "insert into raw_orders select * from raw_orders order by order_id limit 1"
                            )

                called = False

                def _never_call(_ctx):
                    nonlocal called
                    called = True
                    raise AssertionError("LLM should not be called for controls")

                report = enterprise_repair.run_enterprise_repair(
                    repo,
                    orders=500,
                    baseline_db_path=self.baseline_db,
                    db_setup_fn=_db_setup,
                    propose_fn=_never_call,
                    dry_run=True,
                    fault_label=fault,
                )
                self.assertEqual(report["status"], expected_status)
                self.assertEqual(report["llm_calls"], 0)
                self.assertFalse(called)
                self.assertFalse(report["worktree_opened"])
                self.assertFalse(report["false_edit"])
                self.assertEqual(report["git_diff"], "")
                self.assertEqual(self._branches(repo), [])


if __name__ == "__main__":
    unittest.main()
