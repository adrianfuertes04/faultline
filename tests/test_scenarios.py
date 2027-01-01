"""Unit and integration tests for the multi-scenario dbt evaluation suite."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from faultline.repair import scenarios

has_dbt = importlib.util.find_spec("langgraph") is not None


class ScenarioValidatorTests(unittest.TestCase):
    def test_accepts_cte_and_subquery_and_rewrites_refs(self):
        sc = scenarios.get_scenario("checkout_fanout")
        sql = """
        WITH agg AS (
            SELECT order_id, SUM(amount_cents) AS amount_cents
            FROM payments
            GROUP BY order_id
        )
        SELECT o.channel, SUM(o.order_cents) AS booked_cents, SUM(COALESCE(p.amount_cents, 0)) AS paid_cents
        FROM orders o
        LEFT JOIN agg p ON o.order_id = p.order_id
        GROUP BY o.channel
        """
        rendered = scenarios.validate_scenario_sql(sql, sc)
        self.assertIn("{{ ref('orders') }}", rendered)
        self.assertIn("{{ ref('payments') }}", rendered)
        # CTE alias must not be rewritten to a dbt ref.
        self.assertNotIn("{{ ref('agg') }}", rendered)

    def test_accepts_single_table_dedup_cte(self):
        sc = scenarios.get_scenario("incremental_backfill")
        sql = """
        WITH dedup AS (
            SELECT DISTINCT event_id, event_date, amount_cents
            FROM order_events
        )
        SELECT event_date, COUNT(event_id) AS event_count, SUM(amount_cents) AS gmv_cents
        FROM dedup
        GROUP BY event_date
        """
        rendered = scenarios.validate_scenario_sql(sql, sc)
        self.assertIn("{{ ref('order_events') }}", rendered)
        self.assertNotIn("{{ ref('dedup') }}", rendered)

    def test_rejects_unsafe_or_out_of_scope_sql(self):
        sc = scenarios.get_scenario("late_arrivals")
        bad_queries = [
            "DROP TABLE orders",
            "SELECT * FROM orders",
            "SELECT o.order_date FROM orders o JOIN other s ON o.order_id = s.order_id",
            "SELECT o.order_date FROM orders o LEFT JOIN settlements s ON o.order_id = s.order_id ORDER BY 1",
            "SELECT o.order_date FROM orders o LEFT JOIN settlements s ON o.order_id = s.order_id LIMIT 5",
            "SELECT '{{ x }}' FROM orders o JOIN settlements s ON o.order_id = s.order_id",
            "SELECT 1; SELECT 2",
        ]
        for query in bad_queries:
            with self.assertRaises(ValueError, msg=query):
                scenarios.validate_scenario_sql(query, sc)

    def test_otel_trace_contains_tokens_and_dbt_attributes(self):
        events = [
            {"node": "diagnose", "phase": "started", "time": 100.0, "data": {}},
            {"node": "diagnose", "phase": "finished", "time": 102.0,
             "data": {"before": {"tests": {"a": 0, "b": 2}}}},
            {"node": "predict", "phase": "started", "time": 102.0, "data": {}},
            {"node": "predict", "phase": "finished", "time": 104.5,
             "data": {"proposal": {"model": "Qwen", "prompt_tokens": 210, "tokens": 55, "ms": 2400}}},
        ]
        trace = scenarios.build_otel_trace("abc123", "late_arrivals", 100.0, events, "review")
        spans = trace["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 3)
        self.assertEqual(spans[0]["name"], "faultline.run.late_arrivals")
        predict_attrs = {a["key"]: a["value"] for a in spans[2]["attributes"]}
        self.assertEqual(predict_attrs["gen_ai.usage.input_tokens"]["intValue"], 210)
        self.assertEqual(predict_attrs["gen_ai.usage.output_tokens"]["intValue"], 55)
        self.assertEqual(predict_attrs["faultline.llm.decoding_ms"]["intValue"], 2400)

    def test_ast_and_profile_analyzer_detects_new_bug_classes(self):
        sc_scd = scenarios.get_scenario("scd2_current_flag")
        f_scd = scenarios.analyze_root_cause(sc_scd.source_sql, sc_scd, {
            "orders": {"rows": 4, "columns": ["order_id", "customer_id", "order_cents"],
                       "distinct_counts": {"order_id": 4, "customer_id": 3}, "null_counts": {}},
            "customers_scd": {"rows": 4, "columns": ["version_id", "customer_id", "tier", "is_current"],
                              "distinct_counts": {"version_id": 4, "customer_id": 3}, "null_counts": {}},
        })
        self.assertTrue(any("is_current" in item for item in f_scd))

        sc_del = scenarios.get_scenario("soft_deletes")
        f_del = scenarios.analyze_root_cause(sc_del.source_sql, sc_del, {
            "orders": {"rows": 5, "columns": ["order_id", "channel", "order_cents", "deleted_at"],
                       "distinct_counts": {"order_id": 5}, "null_counts": {"deleted_at": 3}},
        })
        self.assertTrue(any("deleted_at IS NULL" in item for item in f_del))

        sc_rat = scenarios.get_scenario("ratio_of_sums")
        f_rat = scenarios.analyze_root_cause(sc_rat.source_sql, sc_rat, {
            "orders": {"rows": 4, "columns": ["order_id", "channel", "revenue_cents", "margin_cents"],
                       "distinct_counts": {"order_id": 4}, "null_counts": {}},
        })
        self.assertTrue(any("ratio of sums" in item for item in f_rat))

        sc_snap = scenarios.get_scenario("latest_snapshot")
        f_snap = scenarios.analyze_root_cause(sc_snap.source_sql, sc_snap, {
            "order_snapshots": {"rows": 5, "columns": ["snapshot_id", "order_id", "channel", "updated_at", "amount_cents"],
                                "distinct_counts": {"snapshot_id": 5, "order_id": 3}, "null_counts": {}},
        })
        self.assertTrue(any("ROW_NUMBER()" in item for item in f_snap))

    def test_model_cost_estimation(self):
        from faultline import models
        self.assertEqual(len(models.LOCAL_MODELS), 4)
        self.assertGreater(models.estimate_reference_usd("qwen-7b", 2000, 400),
                           models.estimate_reference_usd("qwen-3b", 2000, 400))
        self.assertGreater(models.estimate_reference_usd("qwen-3b", 2000, 400),
                           models.estimate_reference_usd("qwen-0.5b", 2000, 400))


@unittest.skipUnless(has_dbt, "install requirements/dbt.txt")
class ScenarioGraphTests(unittest.TestCase):
    def test_healthy_control_skips_llm_with_zero_false_edits(self):
        propose = Mock()
        sc = scenarios.get_scenario("healthy_checkout")
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / sc.id
            scenarios.materialize_project(project, sc)
            with patch("faultline.repair.scenarios.build_scenario", return_value={
                "tests": {"ok": 0}, "affected": [], "source_failures": [], "profile": {}, "samples": {}
            }):
                wf = scenarios.scenario_graph(project, sc, propose)
                out = list(wf.stream({"attempts": []}, stream_mode="updates"))
        propose.assert_not_called()
        report = [v["report"] for step in out for v in step.values() if "report" in v][0]
        self.assertEqual(report["status"], "no_change")
        self.assertFalse(scenarios.summarize_telemetry(report, 100)["false_edit"])

    def test_broken_source_control_blocks_without_calling_llm(self):
        propose = Mock()
        sc = scenarios.get_scenario("broken_source")
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / sc.id
            scenarios.materialize_project(project, sc)
            with patch("faultline.repair.scenarios.build_scenario", return_value={
                "tests": {"unique_orders_order_id": 1}, "affected": [],
                "source_failures": ["unique_orders_order_id"], "profile": {}, "samples": {}
            }):
                wf = scenarios.scenario_graph(project, sc, propose)
                out = list(wf.stream({"attempts": []}, stream_mode="updates"))
        propose.assert_not_called()
        report = [v["report"] for step in out for v in step.values() if "report" in v][0]
        self.assertEqual(report["status"], "blocked")
        self.assertNotIn("patch", report)
        self.assertFalse(scenarios.summarize_telemetry(report, 100)["false_edit"])

    def test_failed_holdout_returns_failed_without_patch(self):
        sc = scenarios.get_scenario("late_arrivals")
        bad_initial = {"tests": {"settled_cents_reconcile": 2},
                       "affected": ["model.faultline_eval.daily_settlements"],
                       "source_failures": [], "profile": {}, "samples": {}}
        good_initial = {"tests": {"settled_cents_reconcile": 0},
                        "affected": [], "source_failures": [], "profile": {}, "samples": {}}
        proposal = {"sql": (
            "SELECT o.order_date, COUNT(o.order_id) AS order_count, "
            "SUM(COALESCE(s.amount_cents, 0)) AS settled_cents "
            "FROM orders o LEFT JOIN settlements s ON o.order_id = s.order_id GROUP BY o.order_date"
        ), "prompt_tokens": 100, "tokens": 40, "ms": 500}
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / sc.id
            scenarios.materialize_project(project, sc)
            with patch("faultline.repair.scenarios.build_scenario", side_effect=[bad_initial, good_initial, bad_initial]):
                wf = scenarios.scenario_graph(project, sc, lambda _: proposal)
                out = list(wf.stream({"attempts": []}, stream_mode="updates"))
        report = [v["report"] for step in out for v in step.values() if "report" in v][0]
        self.assertEqual(report["status"], "failed")
        self.assertNotIn("patch", report)

    def test_recorded_suite_structure_when_present(self):
        if not scenarios.SUITE_RECORDING.is_file():
            self.skipTest("examples/suite.json not recorded yet")
        suite = json.loads(scenarios.SUITE_RECORDING.read_text(encoding="utf-8"))
        self.assertEqual(suite["scorecard"]["false_edits"], 0)
        self.assertEqual(suite["scorecard"]["controls_safe"], suite["scorecard"]["controls_total"])
        self.assertEqual(len(suite["scenarios"]), len(scenarios.SCENARIOS))


if __name__ == "__main__":
    unittest.main()
