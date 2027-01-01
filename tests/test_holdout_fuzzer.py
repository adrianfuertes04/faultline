"""Unit tests for the property-based adversarial holdout fuzzer."""
from __future__ import annotations

import ast
import csv
import io
import json
from pathlib import Path
import unittest

from faultline.evaluation import benchmark_suite as suite
from faultline.evaluation import fuzzer


ROOT = Path(__file__).resolve().parents[1]
REPORT_PATH = ROOT / "examples" / "holdout-fuzzer-report.json"
FORBIDDEN_IMPORTS = {"mcp", "langgraph", "torch", "peft", "faultline.agents.tools"}


class HoldoutFuzzerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.live = fuzzer.evaluate_fuzzer_suite()
        cls.raw_report = REPORT_PATH.read_text(encoding="utf-8")
        cls.recorded = json.loads(cls.raw_report)

    def test_zero_false_rejections_across_references_and_healthy_controls(self) -> None:
        ref_eval = self.live["reference_evaluation"]
        repairs = [s for s in suite.ALL_SCENARIOS if s.category == "repair"]
        self.assertEqual(ref_eval["total_references"], len(repairs))
        self.assertEqual(ref_eval["passed"], len(repairs))
        self.assertEqual(ref_eval["false_rejections"], 0)
        self.assertEqual(ref_eval["false_rejection_rate"], 0.0)
        self.assertEqual(ref_eval["failures"], [])

        healthy = [s for s in suite.ALL_SCENARIOS if s.category == "control_healthy"]
        self.assertTrue(healthy)
        for scenario in healthy:
            with self.subTest(control_healthy=scenario.id):
                res = fuzzer.fuzz_verify_candidate(scenario, scenario.reference_sql)
                self.assertTrue(res["passed"], res)
                self.assertEqual(res["caught_by"], [])

    def test_all_mutants_caught_across_all_five_classes(self) -> None:
        mut_eval = self.live["mutant_evaluation"]
        self.assertGreaterEqual(mut_eval["total_mutants"], 20)
        self.assertEqual(mut_eval["missed"], 0)
        self.assertEqual(mut_eval["caught"], mut_eval["total_mutants"])
        self.assertEqual(mut_eval["catch_rate"], 1.0)
        self.assertEqual(set(mut_eval["by_class"]), set(fuzzer.ADVERSARIAL_CLASSES))

        for cls_name in fuzzer.ADVERSARIAL_CLASSES:
            with self.subTest(adversarial_class=cls_name):
                stats = mut_eval["by_class"][cls_name]
                self.assertGreaterEqual(stats["total"], 4)
                self.assertEqual(stats["missed"], 0)
                self.assertEqual(stats["caught"], stats["total"])
                self.assertEqual(stats["catch_rate"], 1.0)

        for mutant in mut_eval["mutants"]:
            with self.subTest(mutant=mutant["id"]):
                self.assertTrue(mutant["caught"], mutant)
                self.assertIn(mutant["target_class"], mutant["caught_by"])

    def test_reward_dates_missing_coalesce_specifically_caught_by_unmatched_left_join(self) -> None:
        dates = suite.get_scenario("ecommerce_payment_attribution_by_order_opening_date")
        mutant_sql = dates.reference_sql.replace("coalesce(e.delta_cents, 0)", "e.delta_cents")
        self.assertNotEqual(mutant_sql, dates.reference_sql)

        # Confirm the static benchmark suite still lets this mutant bypass (reward=1.0).
        self.assertEqual(suite.score_trajectory(dates, "review", mutant_sql), 1.0)

        res = fuzzer.fuzz_verify_candidate(dates, mutant_sql)
        self.assertFalse(res["passed"])
        self.assertTrue(res["valid_sql"])
        self.assertIn("unmatched_left_join", res["caught_by"])
        self.assertFalse(res["diagnostics"]["unmatched_left_join"]["passed"])

        mut_eval = self.live["mutant_evaluation"]
        self.assertTrue(mut_eval["reward_dates_caught"])
        self.assertIn("unmatched_left_join", mut_eval["reward_dates_caught_by"])
        self.assertEqual(mut_eval["reward_dates_benchmark_suite_reward"], 1.0)

        # Also isolate just the synthesized unmatched_left_join fixture in DuckDB.
        fixtures = fuzzer.synthesize_adversarial_holdouts(dates)
        unmatched = next(f for f in fixtures if f["class"] == "unmatched_left_join")
        with fuzzer._connect_readonly_sandbox() as db:
            suite._load(db, dates, unmatched["fixtures"])
            self.assertEqual(suite._source_failures(db, dates), [])
            exp_rows = db.execute(suite.validate_candidate_sql(dates, dates.reference_sql)).fetchall()
            act_rows = db.execute(suite.validate_candidate_sql(dates, mutant_sql)).fetchall()
        self.assertFalse(fuzzer._same_rows(act_rows, exp_rows))

    def test_all_five_classes_applicable_and_deterministic(self) -> None:
        seen_classes: set[str] = set()
        for scenario in suite.ALL_SCENARIOS:
            first = fuzzer.synthesize_adversarial_holdouts(scenario)
            second = fuzzer.synthesize_adversarial_holdouts(scenario)
            self.assertEqual(first, second, f"Non-deterministic synthesis for {scenario.id}")
            self.assertTrue(first, f"No holdouts synthesized for {scenario.id}")

            emitted = [item["class"] for item in first]
            self.assertEqual(len(emitted), len(set(emitted)), scenario.id)
            seen_classes.update(emitted)

            for item in first:
                self.assertIn(item["class"], fuzzer.ADVERSARIAL_CLASSES)
                self.assertEqual(set(item["fixtures"]), set(scenario.seeds))
                for table, content in item["fixtures"].items():
                    exp_header = next(csv.reader(io.StringIO(scenario.seeds[table])))
                    act_header = next(csv.reader(io.StringIO(content)))
                    self.assertEqual(act_header, exp_header, (scenario.id, item["class"], table))

                if scenario.category != "control_source":
                    with fuzzer._connect_readonly_sandbox() as db:
                        suite._load(db, scenario, item["fixtures"])
                        self.assertEqual(
                            suite._source_failures(db, scenario),
                            [],
                            (scenario.id, item["class"]),
                        )

            if scenario.family in ("late_arrivals", "join_fanout", "refund_leakage"):
                self.assertIn("unmatched_left_join", emitted, scenario.id)
                self.assertNotIn("zero_denominator", emitted, scenario.id)
                self.assertNotIn("utc_boundary_shift", emitted, scenario.id)
            elif scenario.family == "ratio_of_sums":
                self.assertIn("zero_denominator", emitted, scenario.id)
                self.assertNotIn("unmatched_left_join", emitted, scenario.id)
                self.assertNotIn("utc_boundary_shift", emitted, scenario.id)
            elif scenario.family in ("incremental_backfill", "window_snapshot"):
                self.assertIn("retry_duplicates", emitted, scenario.id)
                self.assertNotIn("unmatched_left_join", emitted, scenario.id)
            elif scenario.family == "boundary_tz_drift":
                self.assertIn("utc_boundary_shift", emitted, scenario.id)
                utc = next(i for i in first if i["class"] == "utc_boundary_shift")
                joined_ts = " ".join(utc["metadata"]["timestamps"])
                self.assertIn("23:30:00", joined_ts)
                self.assertIn("00:15:00", joined_ts)
                self.assertIn("23:59:59.999999", joined_ts)
            elif scenario.family in ("scd2_overlap", "soft_deletes", "null_propagation"):
                self.assertIn("null_propagation", emitted, scenario.id)
                self.assertNotIn("unmatched_left_join", emitted, scenario.id)
                self.assertNotIn("utc_boundary_shift", emitted, scenario.id)

        self.assertEqual(seen_classes, set(fuzzer.ADVERSARIAL_CLASSES))

    def test_invalid_sql_rejected_without_executing(self) -> None:
        scenario = suite.get_scenario("ecommerce_payment_attribution_by_order_opening_date")
        for bad_sql in (
            "COPY (SELECT 1) TO 'out.csv'",
            scenario.reference_sql + "; DROP TABLE ecommerce_orders",
            scenario.reference_sql + " ORDER BY 1 LIMIT 1",
        ):
            with self.subTest(bad_sql=bad_sql):
                res = fuzzer.fuzz_verify_candidate(scenario, bad_sql)
                self.assertFalse(res["passed"])
                self.assertFalse(res["valid_sql"])
                self.assertTrue(res["validation_error"])

    def test_equal_and_same_rows_edge_cases(self) -> None:
        self.assertTrue(fuzzer._equal(None, None))
        self.assertFalse(fuzzer._equal(None, 0))
        self.assertFalse(fuzzer._equal(True, 1))
        self.assertFalse(fuzzer._equal(float("nan"), float("nan")))
        self.assertFalse(fuzzer._equal(float("inf"), None))
        self.assertTrue(fuzzer._equal(float("inf"), float("inf")))
        self.assertTrue(fuzzer._equal(1.0, 1.0000005))
        self.assertFalse(fuzzer._equal(1.0, 1.000002))
        self.assertTrue(fuzzer._same_rows([(1, None), (2, 1.0)], [(2, 1.0000004), (1, None)]))
        self.assertFalse(fuzzer._same_rows([(1, None), (1, None)], [(1, None), (1, 0)]))

    def test_recorded_report_schema_matches_live_and_has_no_path_leaks(self) -> None:
        self.assertEqual(
            self.raw_report,
            json.dumps(self.recorded, indent=2, allow_nan=False) + "\n",
        )
        self.assertNotRegex(
            self.raw_report,
            r"(?i)c:[\\/]+users|appdata|temp\\|\.t3|adria\\|/home/|/users/",
        )
        self.assertEqual(
            set(self.recorded),
            {"adversarial_classes", "reference_evaluation", "mutant_evaluation", "coverage"},
        )
        self.assertEqual(self.recorded["adversarial_classes"], list(fuzzer.ADVERSARIAL_CLASSES))
        self.assertEqual(self.recorded["reference_evaluation"]["false_rejections"], 0)
        self.assertEqual(self.recorded["mutant_evaluation"]["missed"], 0)
        self.assertEqual(self.recorded["mutant_evaluation"]["catch_rate"], 1.0)
        self.assertTrue(self.recorded["mutant_evaluation"]["reward_dates_caught"])
        self.assertEqual(self.recorded, self.live)

    def test_minimal_top_level_imports(self) -> None:
        tree = ast.parse((ROOT / "src/faultline/evaluation/fuzzer.py").read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
                imported.add(node.module)
        imported.update({name.split(".")[0] for name in imported})
        self.assertFalse(imported & FORBIDDEN_IMPORTS, imported & FORBIDDEN_IMPORTS)


if __name__ == "__main__":
    unittest.main()
