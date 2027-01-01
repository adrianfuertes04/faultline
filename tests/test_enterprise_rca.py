"""Offline contract and graph tests, plus a real six-build dbt replay."""
import json
from pathlib import Path
import shutil
import unittest

from faultline.analysis.enterprise_rca import evaluate_enterprise_rca, localize_dag
from faultline.evaluation.warehouse_scale import FAULTS


REPORT = Path(__file__).resolve().parents[1] / "examples" / "enterprise-rca-benchmark.json"
OUTCOMES = {
    "healthy": (None, "no_change", None),
    "int_payment_fanout": ("int_order_payments", "repair", "paid_totals_reconcile"),
    "scd2_missing_current": ("int_customer_current", "repair", "unique_int_customer_current_customer_id"),
    "incremental_watermark_drift": ("int_daily_incremental_events", "repair", "incremental_gmv_reconcile"),
    "mart_margin_unweighted": ("mart_margin_analytics", "repair", "margin_weighted_reconcile"),
    "upstream_pk_corruption": ("raw_orders", "block_upstream", "source_unique_raw_raw_orders_order_id"),
}


class LocalizationTests(unittest.TestCase):
    def setUp(self):
        # Same topological order and fields as rca.parse_dbt_dag.
        self.dag = {
            "nodes": [
                {"name": "unrelated", "depends_on": [], "status": "healthy"},
                {"name": "staging", "depends_on": [], "status": "healthy"},
                {"name": "subtotal", "depends_on": ["staging"], "status": "healthy"},
                {"name": "summary", "depends_on": ["subtotal", "staging"], "status": "failed"},
            ],
            "tests": {
                "reconcile": {"status": "fail", "subject_nodes": ["summary"]},
                "key_check": {"status": "pass", "subject_nodes": ["staging"]},
            },
        }

    def test_downstream_symptom_walks_only_its_ancestors(self):
        inspected = []

        def diverges(name):
            inspected.append(name)
            return name in {"unrelated", "subtotal", "summary"}

        self.assertEqual(localize_dag(self.dag, diverges), ("subtotal", "repair", ["reconcile"]))
        self.assertEqual(inspected, ["staging", "subtotal"])

    def test_warning_alone_can_localize_a_mart(self):
        self.dag["tests"]["reconcile"]["status"] = "warn"
        result = localize_dag(self.dag, lambda name: name == "summary")
        self.assertEqual(result, ("summary", "repair", ["reconcile"]))

    def test_earliest_divergence_across_multiple_tests(self):
        self.dag["tests"]["key_check"]["status"] = "warn"
        result = localize_dag(self.dag, lambda name: True)
        self.assertEqual(result, ("staging", "repair", ["key_check", "reconcile"]))

    def test_source_failure_preempts_downstream_model_probes(self):
        self.dag["tests"]["pk"] = {"status": "fail", "source": "raw", "subject_nodes": []}
        self.assertEqual(localize_dag(self.dag, self.fail), ("raw", "block_upstream", ["pk", "reconcile"]))

    def test_corrupted_seed_preempts_repairs(self):
        self.dag["nodes"][1]["status"] = "source_corrupted"
        self.assertEqual(localize_dag(self.dag, self.fail), ("staging", "block_upstream", ["reconcile"]))

    def test_healthy(self):
        self.dag["tests"]["reconcile"]["status"] = "pass"
        self.dag["nodes"][-1]["status"] = "healthy"
        self.assertEqual(localize_dag(self.dag, self.fail), (None, "no_change", []))


class EnterpriseReportTests(unittest.TestCase):
    def setUp(self):
        self.report = json.loads(REPORT.read_text(encoding="utf-8"))

    def test_recorded_schema_and_accuracy(self):
        report = self.report
        self.assertEqual(set(report), {
            "total_cases", "correct", "accuracy", "models_count", "orders", "raw_rows", "cases",
        })
        self.assertEqual(report["models_count"], 16)
        self.assertEqual(report["orders"], 5000)
        self.assertEqual(report["raw_rows"], 5000 + 13099 + 7614 + 1500 + 4737)
        cases = report["cases"]
        self.assertCountEqual([c["fault"] for c in cases], ["healthy", *FAULTS])
        self.assertEqual(report["total_cases"], len(cases))
        for case in cases:
            with self.subTest(fault=case["fault"]):
                self.assertEqual(set(case), {
                    "fault", "expected_culprit", "actual_culprit", "expected_action",
                    "actual_action", "correct", "failing_tests", "elapsed_ms",
                })
                culprit, action, test = OUTCOMES[case["fault"]]
                self.assertEqual((case["expected_culprit"], case["expected_action"]), (culprit, action))
                actual = case["actual_culprit"], case["actual_action"]
                self.assertIs(case["correct"], actual == (culprit, action))
                self.assertIsInstance(case["failing_tests"], list)
                if test:
                    self.assertIn(test, case["failing_tests"])
                else:
                    self.assertEqual(case["failing_tests"], [])
                self.assertIs(type(case["elapsed_ms"]), int)
                self.assertGreater(case["elapsed_ms"], 0)
        correct = sum(c["correct"] for c in cases)
        self.assertEqual(report["correct"], correct)
        self.assertEqual(report["accuracy"], correct / len(cases))

    def test_no_local_paths(self):
        # All keys and string values in this report are portable identifiers.
        def check(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    check(key)
                    check(item)
            elif isinstance(value, list):
                for item in value:
                    check(item)
            elif isinstance(value, str):
                self.assertRegex(value, r"^[A-Za-z_][A-Za-z_0-9]*$")

        check(self.report)

    @unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
    def test_live_replay(self):
        live = evaluate_enterprise_rca(orders=1000)
        self.assertEqual(live["models_count"], 16)
        self.assertEqual(live["orders"], 1000)
        self.assertEqual(live["raw_rows"], 1000 + 2583 + 1524 + 300 + 948)
        self.assertEqual(live["correct"], len(OUTCOMES))
        recorded = {case["fault"]: case for case in self.report["cases"]}
        self.assertCountEqual([case["fault"] for case in live["cases"]], recorded.keys())
        for case in live["cases"]:
            with self.subTest(fault=case["fault"]):
                for key in ("actual_culprit", "actual_action", "correct", "failing_tests"):
                    self.assertEqual(case[key], recorded[case["fault"]][key])


if __name__ == "__main__":
    unittest.main()
