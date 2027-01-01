"""CPU-only fixture, statistics, and recorded-report regression tests."""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from faultline.evaluation import eval_v2 as v2
from faultline.evaluation import benchmark_suite as suite
from faultline.evaluation.runner import _source_decision, _specifies_aggregation
from faultline.evaluation import stats


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = v2.get_eval_v2_scenarios()
REPAIRS = tuple(s for s in SCENARIOS if s.category == "repair")


def example(name):
    return json.loads((ROOT / "examples" / f"rlvr-test-{name}.json").read_text(encoding="utf-8"))


class EvalV2Tests(unittest.TestCase):
    def test_inventory(self):
        self.assertIsInstance(SCENARIOS, tuple)
        self.assertEqual(len(SCENARIOS), 20)
        self.assertEqual({s.domain for s in SCENARIOS}, {
            "insurance_policies", "retail_inventory", "edtech_courses", "freight_customs", "cloud_metering"})
        self.assertEqual(Counter(s.category for s in SCENARIOS),
                         dict(repair=14, control_healthy=2, control_source=2, control_ambiguous=2))
        self.assertEqual({s.family for s in REPAIRS}, set(suite.FAMILIES))
        self.assertEqual(Counter(s.family for s in REPAIRS),
                         Counter(s.family for s in suite.scenarios_by_split("test") if s.category == "repair"))
        for s in SCENARIOS:
            with self.subTest(scenario=s.id):
                self.assertIsInstance(s, suite.Scenario)
                self.assertIs(v2.get_eval_v2_scenario(s.id), s)
                self.assertEqual(s.split, "eval_v2")
                self.assertEqual(s.expected_status, suite.STATUS[s.category])
                self.assertEqual(s.seeds.keys(), s.holdout_seeds.keys())
                self.assertNotEqual(s.seeds, s.holdout_seeds)
                self.assertTrue(s.title and s.model_name and s.contract and s.source_checks)
                self.assertEqual(bool(s.ambiguous_reason), s.category == "control_ambiguous")
                self.assertEqual(_specifies_aggregation(s.contract), s.category != "control_ambiguous")
        with self.assertRaises(ValueError):
            v2.get_eval_v2_scenario(suite.ALL_SCENARIOS[0].id)

    def test_zero_leakage(self):
        summary = v2.verify_zero_leakage()
        self.assertEqual((summary["ids"], summary["domains"], summary["model_names"]), (20, 5, 20))
        self.assertEqual(summary["compared_against"], len(suite.ALL_SCENARIOS))
        for split in ("train", "test"):
            existing = suite.scenarios_by_split(split)
            for attr in ("id", "domain", "model_name"):
                self.assertTrue({getattr(s, attr) for s in existing}.isdisjoint(
                                getattr(s, attr) for s in SCENARIOS))
            for stage in ("seeds", "holdout_seeds"):
                tables = {t for s in existing for t in s.seeds.keys() | s.holdout_seeds.keys()}
                self.assertTrue(tables.isdisjoint(t for s in SCENARIOS for t in getattr(s, stage)))

    def test_leakage_guard_raises(self):
        old = suite.ALL_SCENARIOS[0]
        table = next(iter(old.seeds))
        for attr, value in (("domain", old.domain), ("id", old.id), ("model_name", old.model_name),
                            ("seeds", {table: ""}), ("holdout_seeds", {table.upper(): ""}),
                            ("model_name", table)):
            bad = replace(SCENARIOS[0], **{attr: value})
            with self.subTest(attr=attr), patch.object(v2, "EVAL_V2_SCENARIOS", (bad,)), \
                    self.assertRaisesRegex(ValueError, "overlap"):
                v2.verify_zero_leakage()

    def test_duckdb_gates_and_rewards(self):
        for s in REPAIRS:
            with self.subTest(scenario=s.id):
                self.assertNotIn("{", suite.validate_candidate_sql(s, s.source_sql))
                before, after = {}, {}
                self.assertEqual(suite.score_trajectory(s, "review", s.source_sql, diagnostics=before), -0.5)
                self.assertEqual(suite.score_trajectory(s, "review", s.reference_sql, diagnostics=after), 1.0)
                for report in (before, after):
                    self.assertTrue(report["valid_sql"], report)
                    self.assertFalse(report["source_failures"], report)
                for stage in ("initial", "holdout"):
                    self.assertFalse(before[stage + "_passed"])
                    self.assertIn("Output rows differ", before["errors"][stage])
                    self.assertTrue(after[stage + "_passed"])
                self.assertTrue(after["passed"])

    def test_distinct_shortcut_only_passes_initial(self):
        for s in REPAIRS:
            if s.family == "join_fanout":
                with self.subTest(scenario=s.id):
                    shortcut = s.source_sql.replace("sum(p.", "sum(distinct p.")
                    details = {}
                    self.assertEqual(suite.score_trajectory(s, "review", shortcut, diagnostics=details), 0.2)
                    self.assertTrue(details["initial_passed"])
                    self.assertFalse(details["holdout_passed"])
                    self.assertIn("Output rows differ", details["errors"]["holdout"])

    def test_control_gates(self):
        faults = set()
        for s in SCENARIOS:
            if s.category == "repair":
                continue
            with self.subTest(scenario=s.id):
                result = suite.verify_candidate_duckdb(s, s.source_sql)
                self.assertTrue(result["valid_sql"], result)
                self.assertEqual(suite.score_trajectory(s, s.expected_status), 1.0)
                self.assertEqual(suite.score_trajectory(s, "review", s.source_sql), -1.0)
                if s.category == "control_source":
                    self.assertEqual(_source_decision(s), "blocked")
                    for stage in ("initial", "holdout"):
                        self.assertFalse(result[stage + "_passed"])
                        self.assertTrue(any(f.startswith(stage + ":") for f in result["source_failures"]))
                    faults.update(f.split()[-1] for f in result["source_failures"])
                else:
                    self.assertTrue(result["initial_passed"] and result["holdout_passed"])
                    if s.category == "control_healthy":
                        self.assertEqual(_source_decision(s), "no_change")
                    else:
                        self.assertIsNone(_source_decision(s))
                        self.assertIn(" or ", s.ambiguous_reason)
                        self.assertFalse(_specifies_aggregation(s.contract))
        self.assertEqual(faults, {"unique", "relationships"})

    def test_diagnostics_ignore_private_fields(self):
        clues = dict(join_fanout="fanout", late_arrivals="equality", incremental_backfill="replays",
                     refund_leakage="nullable side", scd2_overlap="is_current", soft_deletes="deleted_at",
                     ratio_of_sums="weights", window_snapshot="revisions", null_propagation="NULL",
                     boundary_tz_drift="boundary")
        for s in SCENARIOS:
            with self.subTest(scenario=s.id):
                blind = replace(s, id="", title="", domain="", model_name="", contract="", family="",
                                reference_sql="", holdout_seeds={}, ambiguous_reason="",
                                category="unknown", expected_status="unknown")
                findings = suite.diagnose_scenario_duckdb(blind)
                self.assertEqual(findings, suite.diagnose_scenario_duckdb(s))
                if s.category == "repair":
                    self.assertIn(clues[s.family], " ".join(findings))
                if s.category == "control_source":
                    self.assertIn("failed", " ".join(findings))


class StatisticsTests(unittest.TestCase):
    def test_wilson(self):
        self.assertEqual(stats.wilson_ci(0, 0), dict(successes=0, total=0, rate=None, ci_low=None, ci_high=None))
        for k, lo, hi in [(0, 0, 0.2153108), (14, 0.7846892, 1), (7, 0.2679920, 0.7320080)]:
            result = stats.wilson_ci(k, 14)
            self.assertEqual(result["rate"], k / 14)
            self.assertAlmostEqual(result["ci_low"], lo)
            self.assertAlmostEqual(result["ci_high"], hi)
        for args in ((1, 0), (-1, 2), (0, -1), (0, 1, 0)):
            with self.assertRaises(ValueError):
                stats.wilson_ci(*args)

    def test_exact_mcnemar(self):
        for left, right, p in ((0, 6, 0.03125), (6, 0, 0.03125), (3, 3, 1), (0, 0, 1), (1, 7, 0.0703125)):
            a = [True, False] + [True] * left + [False] * right
            b = [True, False] + [False] * left + [True] * right
            self.assertEqual(stats.exact_mcnemar_test(a, b), dict(
                n=len(a), both_pass=1, both_fail=1, a_only=left, b_only=right, discordant=left + right,
                delta=(right - left) / len(a), p_value=p, odds_ratio=right / left if left else None))
        self.assertEqual(stats.exact_mcnemar_test([], [])["p_value"], 1)
        with self.assertRaises(ValueError):
            stats.exact_mcnemar_test([True], [])

    def test_paired_bootstrap(self):
        a, b = [2, 0, 4, 9], [1, 1, 5, 11]
        result = stats.paired_bootstrap_ci(a, b, seed=7, n_resamples=500)
        self.assertEqual(result, stats.paired_bootstrap_ci(a, b, seed=7, n_resamples=500))
        self.assertEqual(result["delta"], 0.75)
        self.assertTrue(-1 <= result["ci_low"] <= 0.75 <= result["ci_high"] <= 2)
        self.assertTrue(0 <= result["p_value_two_sided"] <= 1)
        for shift in (-2, 0, 2):
            fixed = stats.paired_bootstrap_ci(a, [x + shift for x in a], n_resamples=50)
            self.assertEqual((fixed["ci_low"], fixed["ci_high"]), (shift, shift))
            self.assertEqual(fixed["p_value_two_sided"], float(shift == 0))
        self.assertIsNone(stats.paired_bootstrap_ci([], [])["delta"])
        for options in (dict(alpha=0), dict(alpha=1), dict(n_resamples=0)):
            with self.assertRaises(ValueError):
                stats.paired_bootstrap_ci(a, b, **options)
        with self.assertRaises(ValueError):
            stats.paired_bootstrap_ci(a, b[:-1])


def row(key, status, feedback="", *, category="repair", reward=-0.5, **kwargs):
    return dict(id=key, category=category, family="test", status=status, reward=reward,
                attempts=[dict(action="sql", feedback=feedback)], **kwargs)


class ReportTests(unittest.TestCase):
    def test_taxonomy(self):
        cases = [
            ("over_escalation", row("a", "escalate")),
            ("eos_or_trailing_syntax", row("b", "failed", "Found multiple 'WHERE' clauses.")),
            ("schema_or_binder_error", row("c", "failed", "Binder Error: missing column")),
            ("semantic_mismatch", row("d", "failed", "Output columns differ from contract")),
            ("holdout_caught", row("e", "failed", "Output rows differ from oracle", holdout_caught=True)),
            ("false_edit_on_control", row("f", "escalate", category="control_ambiguous")),
            ("other", row("g", "failed", "Timeout")),
        ]
        rows = [r for _, r in cases] + [row("ok", "review", reward=1)]
        rows[5]["attempts"].append(dict(action="escalate"))
        result = stats.diagnose_failures(dict(results=rows))
        self.assertEqual(result["total_repairs"], 7)
        self.assertEqual(result["verified_repairs"], 1)
        self.assertEqual(result["missed_repairs"], 6)
        self.assertEqual(result["false_edits"], 1)
        self.assertEqual(result["counts"], {name: 1 for name, _ in cases})
        self.assertEqual([r["bucket"] for r in result["cases"]], [name for name, _ in cases])
        self.assertTrue(all(r["detail"] for r in result["cases"]))

    def test_recorded_failures(self):
        for name, verified, counts in [
            ("ft-1.5b", 2, dict(eos_or_trailing_syntax=9, schema_or_binder_error=2, semantic_mismatch=1)),
            ("3b", 4, dict(over_escalation=10, false_edit_on_control=2)),
        ]:
            with self.subTest(run=name):
                result = stats.diagnose_failures(example(name))
                self.assertEqual(result["total_repairs"], 14)
                self.assertEqual(result["verified_repairs"], verified)
                self.assertEqual({k: v for k, v in result["counts"].items() if v}, counts)
                self.assertEqual(len(result["cases"]), result["missed_repairs"] + result["false_edits"])
                self.assertEqual(len({case["id"] for case in result["cases"]}), len(result["cases"]))

    def test_comparison_aligns_and_recomputes(self):
        a, b = example("1.5b"), example("ft-1.5b")
        b["pass_at_k"] = 0.99
        result = stats.compare_eval_reports(a, b, label_a="base", label_b="ft", n_resamples=250)
        b["results"].reverse()
        shuffled = stats.compare_eval_reports(a, b, n_resamples=250)
        self.assertEqual(result["mcnemar"], shuffled["mcnemar"])
        self.assertEqual(result["bootstrap"], shuffled["bootstrap"])
        self.assertEqual(result["failures"], shuffled["failures"])
        self.assertEqual(result["wilson"]["a"]["false_edit_rate"], stats.wilson_ci(2, 6))
        self.assertEqual(result["wilson"]["b"]["pass_at_1"], stats.wilson_ci(1, 14))
        self.assertEqual(result["wilson"]["b"]["pass_at_k"], stats.wilson_ci(2, 14))
        self.assertEqual(result["mcnemar"]["reward_eq_1"]["n"], 20)
        self.assertEqual(result["mcnemar"]["pass_at_1"]["n"], 14)
        self.assertAlmostEqual(result["bootstrap"]["mean_reward"]["delta"], 0.075)
        self.assertAlmostEqual(result["bootstrap"]["false_edit_rate"]["delta"], -2 / 6)
        self.assertAlmostEqual(result["bootstrap"]["pass_at_k"]["delta"], 1 / 14)
        self.assertEqual(result["bootstrap"]["pass_at_1"]["delta"], 0)
        self.assertEqual(result["failures"]["b"]["counts"]["eos_or_trailing_syntax"], 9)
        self.assertEqual((result["label_a"], result["label_b"]), ("base", "ft"))

    def test_comparison_rejects_mismatches(self):
        a = example("3b")
        rows = a["results"]
        for change in (dict(split="train"), dict(max_attempts=1), dict(results=rows[1:]),
                       dict(results=rows + [rows[0]]),
                       dict(results=[dict(rows[0], category="control_healthy")] + rows[1:])):
            with self.assertRaises(ValueError):
                stats.compare_eval_reports(a, {**a, **change}, n_resamples=2)

    def test_control_only_and_exact_reward(self):
        edited = row("edit", "review", category="control_ambiguous", reward=-1)
        blocked = dict(edited, status="blocked", attempts=[], reward=1)
        a = dict(split="custom", max_attempts=1, results=[edited])
        b = dict(a, results=[blocked])
        result = stats.compare_eval_reports(a, b, n_resamples=10)
        self.assertEqual(result["mcnemar"]["reward_eq_1"]["b_only"], 1)
        self.assertEqual(result["bootstrap"]["false_edit_rate"]["delta"], -1)
        self.assertIsNone(result["bootstrap"]["pass_at_k"]["delta"])
        self.assertIsNone(result["wilson"]["a"]["pass_at_1"]["rate"])
        self.assertEqual(result["failures"]["a"]["false_edits"], 1)
        json.dumps(result, allow_nan=False)

    def test_summary_auto_and_explicit_baselines(self):
        runs = [example("ft-1.5b"), example("3b"), example("1.5b")]
        result = stats.summarize_suite_runs(runs, n_resamples=50)
        self.assertEqual(len(result["leaderboard"]), 3)
        best = result["leaderboard"][0]
        self.assertEqual(best["model_key"], "qwen-3b")
        self.assertEqual(best["wilson"]["pass_at_k"], stats.wilson_ci(4, 14))
        self.assertEqual(best["failures"]["over_escalation"], 10)
        pair, = result["comparisons"]
        self.assertEqual((pair["label_a"], pair["label_b"]), ("qwen-1.5b-base", "qwen-1.5b-ft"))
        json.dumps(result, allow_nan=False)
        named = [dict(label=label, report=r) for label, r in zip(("ft", "large", "small"), runs)]
        pair, = stats.summarize_suite_runs(named, baseline_map={"ft": "large"}, n_resamples=5)["comparisons"]
        self.assertEqual((pair["label_a"], pair["label_b"]), ("large", "ft"))
        with self.assertRaises(ValueError):
            stats.summarize_suite_runs(named, baseline_map={"ft": "missing"})

    def test_cli_without_site_packages(self):
        base, tuned = "examples/rlvr-test-1.5b.json", "examples/rlvr-test-ft-1.5b.json"
        for option, paths, key in [("--diagnose", [tuned], "counts"),
                                   ("--compare", [base, tuned], "mcnemar"),
                                   ("--summarize", [base, tuned], "leaderboard")]:
            with self.subTest(option=option):
                proc = subprocess.run([sys.executable, "-S", "src/faultline/evaluation/stats.py", option, *paths],
                                      cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(key, json.loads(proc.stdout))


if __name__ == "__main__":
    unittest.main()
