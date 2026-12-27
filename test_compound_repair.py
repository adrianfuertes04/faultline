"""Unit and optional dbt+worktree integration tests for compound_repair.py."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import duckdb

import compound_repair
import enterprise_repair
import warehouse_scale

ROOT = Path(__file__).resolve().parent
RECORDED = ROOT / "examples" / "compound-repair-report.json"


class CompoundRepairUnitTests(unittest.TestCase):
    def test_no_heavy_top_level_imports(self):
        forbidden = {"mcp", "langgraph", "torch", "peft", "agent_tools"}
        loaded = {name.split(".", 1)[0] for name in sys.modules}
        # Only verify compound_repair itself does not pull in heavy dependencies in fresh import.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, compound_repair; "
                "bad = sorted({'mcp','langgraph','torch','peft','agent_tools'} & "
                "{m.split('.', 1)[0] for m in sys.modules}); "
                "assert not bad, bad",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout or str(loaded & forbidden))

    def test_inject_compound_faults_preserves_template_and_skips_upstream(self):
        payments_tpl = warehouse_scale.PROJECT / "models/intermediate/int_order_payments.sql"
        margin_tpl = warehouse_scale.PROJECT / "models/marts/mart_margin_analytics.sql"
        before_payments = payments_tpl.read_bytes()
        before_margin = margin_tpl.read_bytes()

        with tempfile.TemporaryDirectory() as tmp:
            repo = compound_repair.inject_compound_faults(
                Path(tmp) / "repo",
                ("int_payment_fanout", "mart_margin_unweighted", "upstream_pk_corruption"),
            )
            self.assertIn(
                "stg_order_items",
                (repo / "models/intermediate/int_order_payments.sql").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "avg({{ safe_divide('margin_cents', 'amount_cents') }})",
                (repo / "models/marts/mart_margin_analytics.sql").read_text(encoding="utf-8"),
            )
            branch = subprocess.run(
                ["git", "-C", str(repo), "branch", "--show-current"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(branch, "main")
            status = subprocess.run(
                ["git", "-C", str(repo), "status", "--short"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(status, "")

        self.assertEqual(payments_tpl.read_bytes(), before_payments)
        self.assertEqual(margin_tpl.read_bytes(), before_margin)

    def test_inject_compound_faults_rejects_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                compound_repair.inject_compound_faults(Path(tmp) / "bad1", ("nonexistent_fault",))
            with self.assertRaises(ValueError):
                compound_repair.inject_compound_faults(
                    Path(tmp) / "bad2", ("int_payment_fanout", "int_payment_fanout")
                )
            with self.assertRaises(ValueError):
                compound_repair.inject_compound_faults(
                    warehouse_scale.PROJECT / "nested", ("int_payment_fanout",)
                )

    def test_oracle_sqls_pass_validation_and_preserve_envelopes(self):
        model_paths = {
            "int_order_payments": "models/intermediate/int_order_payments.sql",
            "int_customer_current": "models/intermediate/int_customer_current.sql",
            "int_daily_incremental_events": "models/intermediate/int_daily_incremental_events.sql",
            "mart_margin_analytics": "models/marts/mart_margin_analytics.sql",
        }
        for model_name, rel in model_paths.items():
            with self.subTest(model=model_name):
                orig = (warehouse_scale.PROJECT / rel).read_text(encoding="utf-8")
                out = enterprise_repair.validate_enterprise_sql(
                    warehouse_scale.PROJECT,
                    model_name,
                    compound_repair.ORACLE_SQL_BY_MODEL[model_name],
                    orig,
                )
                self.assertIn("{{ ref(", out)
                if model_name == "int_daily_incremental_events":
                    self.assertTrue(out.startswith("{{ config("))
                    self.assertIn("{% if is_incremental() %}", out)
                    self.assertIn("{% endif %}", out)

    def test_extract_diff_files_parses_multi_file_diff(self):
        sample = (
            "diff --git a/models/intermediate/int_order_payments.sql b/models/intermediate/int_order_payments.sql\n"
            "--- a/models/intermediate/int_order_payments.sql\n"
            "+++ b/models/intermediate/int_order_payments.sql\n"
            "@@ -1,2 +1,1 @@\n"
            "-bad\n"
            "diff --git a/models/marts/mart_margin_analytics.sql b/models/marts/mart_margin_analytics.sql\n"
            "--- a/models/marts/mart_margin_analytics.sql\n"
            "+++ b/models/marts/mart_margin_analytics.sql\n"
            "@@ -1,2 +1,1 @@\n"
            "-avg\n"
        )
        self.assertEqual(
            compound_repair._extract_diff_files(sample),
            [
                "models/intermediate/int_order_payments.sql",
                "models/marts/mart_margin_analytics.sql",
            ],
        )

    @unittest.skipUnless(RECORDED.is_file(), "examples/compound-repair-report.json not generated yet")
    def test_recorded_report_schema_and_path_hygiene(self):
        text = RECORDED.read_text(encoding="utf-8")
        for forbidden in ("C:\\Users", "C:/Users", "AppData", "Temp\\"):
            self.assertNotIn(forbidden, text)
        data = json.loads(text)
        self.assertEqual(data["model_label"], "oracle_callback")
        self.assertEqual(data["models_count"], 16)
        self.assertEqual(data["scenarios_total"], 4)
        self.assertEqual(data["scenarios_passed"], 4)
        self.assertTrue(data["all_passed"])
        for scenario in data["scenarios"]:
            self.assertTrue(scenario["passed"], scenario["fault_label"])
            if scenario["expected_status"] == "blocked":
                self.assertEqual(scenario["status"], "blocked")
                self.assertEqual(scenario["worktrees_opened"], 0)
                self.assertEqual(scenario["llm_calls"], 0)
                self.assertFalse(scenario["false_edit"])
                self.assertEqual(scenario["diff_file_count"], 0)
            else:
                self.assertEqual(scenario["status"], "review")
                self.assertEqual(scenario["worktrees_opened"], 1)
                self.assertTrue(scenario["primary_passed"])
                self.assertTrue(scenario["holdout_passed"])
                self.assertEqual(scenario["diff_file_count"], 2)


@unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
class CompoundRepairIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="cmp_repair_base_")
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

    def test_two_layer_compound_repair_in_one_worktree(self):
        faults = ("int_payment_fanout", "mart_margin_unweighted")
        with tempfile.TemporaryDirectory() as tmp:
            repo = compound_repair.inject_compound_faults(Path(tmp) / "compound", faults)
            head_before = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()

            report = compound_repair.run_compound_repair(
                repo,
                baseline_db_path=self.baseline_db,
                propose_fn=lambda ctx: {
                    "sql": compound_repair.ORACLE_SQL_BY_MODEL[ctx["culprit_node"]],
                    "prompt_tokens": 100,
                    "completion_tokens": 40,
                },
                orders=500,
                seed=42,
                dry_run=True,
                model_label="oracle_callback",
                fault_label="+".join(faults),
            )

            self.assertEqual(report["status"], "review", report.get("error"))
            self.assertTrue(report["worktree_opened"])
            self.assertEqual(report["worktrees_opened"], 1)
            self.assertTrue(report["primary_passed"])
            self.assertTrue(report["holdout_passed"])
            self.assertEqual(report["after"]["passed"], report["after"]["total"])
            self.assertEqual(report["holdout"]["passed_tests"], report["holdout"]["total_tests"])
            repaired_models = {layer["model_name"] for layer in report["layers_repaired"]}
            self.assertEqual(repaired_models, {"int_order_payments", "mart_margin_analytics"})
            self.assertEqual(report["diff_file_count"], 2)
            self.assertIn("models/intermediate/int_order_payments.sql", report["git_diff"])
            self.assertIn("models/marts/mart_margin_analytics.sql", report["git_diff"])
            self.assertIn("```diff", report["pr_body"])
            self.assertFalse(report["false_edit"])
            self.assertEqual(self._branches(repo), [])

            status = subprocess.run(
                ["git", "-C", str(repo), "status", "--short"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(status, "")
            head_after = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(head_before, head_after)

    def test_compound_with_upstream_corruption_blocks_cleanly(self):
        faults = ("int_payment_fanout", "upstream_pk_corruption")
        with tempfile.TemporaryDirectory() as tmp:
            repo = compound_repair.inject_compound_faults(Path(tmp) / "blocked", faults)

            def _db_setup(db_path: Path) -> None:
                warehouse_scale.generate_warehouse_data(db_path, 500, holdout=False, seed=42)
                with duckdb.connect(str(db_path)) as conn:
                    conn.execute(
                        "insert into raw_orders select * from raw_orders order by order_id limit 1"
                    )

            called = False

            def _never_call(_ctx):
                nonlocal called
                called = True
                raise AssertionError("propose_fn must not be called when upstream is corrupted")

            report = compound_repair.run_compound_repair(
                repo,
                baseline_db_path=self.baseline_db,
                propose_fn=_never_call,
                orders=500,
                seed=42,
                db_setup_fn=_db_setup,
                dry_run=True,
                model_label="oracle_callback",
                fault_label="+".join(faults),
            )

            self.assertEqual(report["status"], "blocked")
            self.assertEqual(report["culprit_node"], "raw_orders")
            self.assertFalse(report["worktree_opened"])
            self.assertEqual(report["worktrees_opened"], 0)
            self.assertEqual(report["llm_calls"], 0)
            self.assertFalse(called)
            self.assertFalse(report["false_edit"])
            self.assertEqual(report["git_diff"], "")
            self.assertEqual(report["diff_file_count"], 0)
            self.assertEqual(self._branches(repo), [])


if __name__ == "__main__":
    unittest.main()
