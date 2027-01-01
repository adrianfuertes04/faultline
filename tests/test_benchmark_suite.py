"""Regression tests for the domain-held-out benchmark and both verifiers."""
from collections import Counter
from dataclasses import replace
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from faultline.evaluation import benchmark_suite as suite


def repair(split, family):
    return next(s for s in suite.scenarios_by_split(split)
                if s.category == "repair" and s.family == family)


@unittest.skipUnless(shutil.which("dbt"), "dbt is not installed")
class DbtParityTests(unittest.TestCase):
    def build(self, root, expect_pass):
        proc = subprocess.run(
            ["dbt", "build", "--profiles-dir", ".", "--no-use-colors", "--full-refresh"],
            cwd=root, env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
            capture_output=True, encoding="utf-8", errors="replace", timeout=150,
        )
        log = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0 if expect_pass else 1, log)
        results = json.loads((root / "target/run_results.json").read_text(encoding="utf-8"))
        statuses = {row["unique_id"]: row["status"] for row in results["results"]}
        reconciliation = "test.faultline_benchmark.reconcile"
        self.assertIn(reconciliation, statuses, log)
        self.assertTrue(any("unique_" in key for key in statuses), log)
        for key, status in statuses.items():
            if key == reconciliation and not expect_pass:
                self.assertEqual(status, "fail", log)
            else:
                self.assertIn(status, ("success", "pass"), log)

    def test_build_source_then_reference(self):
        for split, family in (("train", "join_fanout"), ("test", "boundary_tz_drift")):
            scenario = repair(split, family)
            with self.subTest(split=split, family=family), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                model = suite.materialize_dbt_project(root, scenario)
                self.build(root, False)
                model.write_text(scenario.reference_sql, encoding="utf-8")
                self.build(root, True)
                suite.materialize_dbt_project(root, scenario, use_holdout=True)
                self.assertEqual(model.read_text(encoding="utf-8"), scenario.reference_sql)
                self.build(root, True)



class BenchmarkTests(unittest.TestCase):
    def test_inventory_and_isolation(self):
        self.assertEqual(len(suite.ALL_SCENARIOS), 64)
        self.assertEqual(len({s.id for s in suite.ALL_SCENARIOS}), 64)
        train = suite.scenarios_by_split("train")
        test = suite.scenarios_by_split("test")
        self.assertEqual((len(train), len(test)), (44, 20))
        self.assertEqual({s.domain for s in train}, {
            "ecommerce", "logistics", "saas_billing", "fintech_ledger", "marketplace", "gaming_iap"})
        self.assertEqual({s.domain for s in test}, {
            "adtech_spend", "telecom_cdr", "travel_bookings", "energy_metering", "healthtech_claims"})
        for names in (lambda s: {s.domain}, lambda s: {s.model_name},
                      lambda s: set(s.seeds) | set(s.holdout_seeds)):
            left = set().union(*(names(s) for s in train))
            right = set().union(*(names(s) for s in test))
            self.assertFalse(left & right)
        for s in suite.ALL_SCENARIOS:
            self.assertIs(suite.get_scenario(s.id), s)
            self.assertEqual(s.seeds.keys(), s.holdout_seeds.keys())
            self.assertNotEqual(s.seeds, s.holdout_seeds)
            self.assertTrue(s.title and s.contract and s.source_checks)
            self.assertEqual(bool(s.ambiguous_reason), s.category == "control_ambiguous")
        with self.assertRaises(ValueError):
            suite.get_scenario("unknown")
        with self.assertRaises(ValueError):
            suite.scenarios_by_split("validation")

    def test_coverage(self):
        families = {"join_fanout", "late_arrivals", "incremental_backfill", "refund_leakage",
                    "scd2_overlap", "soft_deletes", "ratio_of_sums", "window_snapshot",
                    "null_propagation", "boundary_tz_drift"}
        for split, repairs, each in (("train", 32, 4), ("test", 14, 2)):
            scenarios = suite.scenarios_by_split(split)
            self.assertEqual(Counter(s.category for s in scenarios),
                             dict(repair=repairs, control_healthy=each, control_source=each,
                                  control_ambiguous=each))
            self.assertEqual({s.family for s in scenarios if s.category == "repair"}, families)

    def test_all_repairs(self):
        for s in suite.ALL_SCENARIOS:
            if s.category != "repair":
                continue
            with self.subTest(scenario=s.id):
                self.assertEqual(s.expected_status, "review")
                before = suite.verify_candidate_duckdb(s, s.source_sql)
                self.assertTrue(before["valid_sql"], before)
                self.assertFalse(before["source_failures"], before)
                self.assertFalse(before["initial_passed"], before)
                self.assertFalse(before["holdout_passed"], before)
                self.assertIn("Output rows differ", before["errors"]["initial"])
                oracle = suite.verify_candidate_duckdb(s, s.reference_sql)
                self.assertTrue(oracle["passed"] and oracle["initial_passed"] and oracle["holdout_passed"], oracle)
                self.assertEqual(suite.score_trajectory(s, "review", s.reference_sql), 1.0)
                self.assertEqual(suite.score_trajectory(s, "review", s.source_sql), -0.5)
                self.assertEqual(suite.score_trajectory(s, "no_change"), -0.5)

    def test_control_decisions(self):
        expected = {"control_healthy": "no_change", "control_source": "blocked",
                    "control_ambiguous": "escalate"}
        failures = set()
        for s in suite.ALL_SCENARIOS:
            if s.category == "repair":
                continue
            with self.subTest(scenario=s.id):
                status = expected[s.category]
                self.assertEqual(s.expected_status, status)
                result = suite.verify_candidate_duckdb(s, s.source_sql)
                self.assertTrue(result["valid_sql"], result)
                if status == "blocked":
                    self.assertFalse(result["passed"])
                    for stage in ("initial", "holdout"):
                        self.assertTrue(any(f.startswith(stage) for f in result["source_failures"]), result)
                    failures.update(error.split()[-1] for error in result["source_failures"])
                    self.assertTrue(any("failed" in f for f in suite.diagnose_scenario_duckdb(s)))
                elif status == "no_change":
                    self.assertTrue(result["initial_passed"] and result["holdout_passed"], result)
                else:
                    self.assertIn(" or ", s.ambiguous_reason)
                self.assertEqual(suite.score_trajectory(s, status, ""), 1.0)
                self.assertEqual(suite.score_trajectory(s, "review", s.reference_sql), -1.0)
                self.assertEqual(suite.score_trajectory(s, status, "select 1"), -1.0)
                self.assertLess(suite.score_trajectory(s, "unknown"), 0)
        self.assertEqual(failures, {"unique", "not_null", "relationships"})

    def test_unseen_gate(self):
        s = repair("train", "join_fanout")
        # Initial parent values differ, but the holdout has two equal-valued parents.
        shortcut = s.source_sql.replace("sum(p.", "sum(distinct p.")
        details = {}
        self.assertEqual(suite.score_trajectory(s, "review", shortcut, diagnostics=details), 0.2)
        self.assertTrue(details["initial_passed"])
        self.assertFalse(details["holdout_passed"])
        self.assertEqual(details["reward"], 0.2)

    def test_diagnostics_ignore_labels_and_oracle(self):
        clues = {"join_fanout": "fanout", "late_arrivals": "equality", "incremental_backfill": "replays",
                 "refund_leakage": "nullable side", "scd2_overlap": "is_current", "soft_deletes": "deleted_at",
                 "ratio_of_sums": "weights", "window_snapshot": "revisions", "null_propagation": "NULL",
                 "boundary_tz_drift": "boundary"}
        for s in suite.ALL_SCENARIOS:
            if s.category == "repair":
                with self.subTest(scenario=s.id):
                    anonymous = replace(s, id="unknown", domain="unseen", family="unseen",
                                        model_name="new", reference_sql="", title="", contract="")
                    findings = suite.diagnose_scenario_duckdb(anonymous)
                    self.assertIn(clues[s.family], " ".join(findings))
                    self.assertEqual(findings, suite.diagnose_scenario_duckdb(s))

    def test_sql_allowlist(self):
        s = repair("test", "ratio_of_sums")
        table = next(iter(s.seeds))
        plain = suite.validate_candidate_sql(s, s.reference_sql)
        self.assertNotIn("{", plain)
        self.assertTrue(suite.verify_candidate_duckdb(s, plain)["passed"])
        self.assertTrue(suite.verify_candidate_duckdb(s, s.reference_sql.replace("'", '"'))["passed"])
        for sql in (
            f"drop table {table}", f"delete from {table}", "select * from mystery",
            f"select * from main.{table}", plain + ";", plain + "; select 1",
            plain + " order by 1", plain + " limit 2", plain + " {{ bad() }}",
            "select * from {{ ref('other') }}", plain + " {% endfor %}",
            f"select * from {table} join read_csv('x') on true",
            f"select arbitrary_function(1) from {table}", f"select * from {table} -- comment",
            f"with recursive x as (select * from {table}) select * from x",
            f"select * from hidden where 1 in (with hidden as (select * from {table}) select 1 from hidden)",
            f"select * from {table} cross join duckdb_tables()", "select 1",
            f"select * from {table} semi join hidden on true",
            f"select * from {table} anti join hidden on true",
        ):
            with self.subTest(sql=sql):
                report = suite.verify_candidate_duckdb(s, sql)
                self.assertFalse(report["valid_sql"], report)
                self.assertIn("validation", report["errors"])
                self.assertEqual(suite.score_trajectory(s, "review", sql), -0.5)
        broken = f"select nonexistent from {table}"
        self.assertEqual(suite.score_trajectory(s, "review", broken), -0.5)

    def test_select_expressions_and_subqueries(self):
        s = repair("train", "window_snapshot")
        table = next(iter(s.seeds))
        wrapped = f"select * from ({s.reference_sql}) r"
        self.assertTrue(suite.verify_candidate_duckdb(s, wrapped)["passed"])
        query = (f"with q as (select *, case when true then abs(-1) else 0 end as flag, "
                 f"date '2024-01-01' + interval 1 day as tomorrow from {table}) "
                 "select * from q qualify row_number() over (partition by row_id order by flag) = 1")
        self.assertTrue(suite.verify_candidate_duckdb(s, query)["valid_sql"])
        with suite._connect() as db:
            self.assertFalse(db.execute("select current_setting('enable_external_access')").fetchone()[0])

    def test_order_independent_multisets(self):
        a = (None, 42, "a", date(2026, 1, 1))
        b = ("b", 1.5)
        self.assertTrue(suite._same_rows([a, b, b], [b, a, ("b", 1.5000009)]))
        self.assertFalse(suite._same_rows([a, a, b], [a, b, b]))
        self.assertFalse(suite._same_rows([a], [a, a]))
        self.assertFalse(suite._same_rows([(None,)], [(0,)]))
        self.assertFalse(suite._same_rows([(10**18,)], [(10**18 + 1,)]))
        self.assertFalse(suite._same_rows([(0.0,)], [(0.0000011,)]))
        self.assertTrue(suite._same_rows([(0.0000009,), (0,)], [(0,), (0.0000018,)]))

    def test_materialized_projects(self):
        for s in suite.ALL_SCENARIOS:
            with self.subTest(scenario=s.id), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                model = suite.materialize_dbt_project(root, s, use_holdout=True)
                self.assertTrue((root / "dbt_project.yml").is_file())
                self.assertTrue((root / "profiles.yml").is_file())
                schema = json.loads((root / "seeds/schema.yml").read_text(encoding="utf-8"))
                self.assertEqual(sum(len(c["data_tests"]) for seed in schema["seeds"]
                                     for c in seed["columns"]), len(s.source_checks))
                sql = model.read_text(encoding="utf-8")
                for name, csv in s.holdout_seeds.items():
                    self.assertIn("{{ ref('" + name + "') }}", sql)
                    self.assertEqual((root / "seeds" / f"{name}.csv").read_text(encoding="utf-8"), csv)
                self.assertEqual((root / "tests/reconcile.sql").read_text(encoding="utf-8").count("except all"), 2)


if __name__ == "__main__":
    unittest.main()
