"""Unit and optional dbt integration tests for drift_monitor.py."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import unittest

from faultline.analysis import drift_monitor

ROOT = Path(__file__).resolve().parents[1]
RECORDED = ROOT / "examples" / "drift-monitor-run.json"

ORACLE_PAYMENT_SQL = """
select
    p.order_id,
    count(*) filter (where p.payment_type = 'capture') as installments,
    sum(case when p.payment_type = 'refund' then p.amount_cents else 0 end) as refund_cents,
    sum(p.amount_cents) as paid_cents,
    max(p.settled_date) as last_settled_date
from stg_payments p
group by p.order_id
"""


class DriftMonitorUnitTests(unittest.TestCase):
    def test_clean_21_day_series_has_zero_false_alerts(self):
        stream = drift_monitor.generate_microbatch_series(days=21, incidents={})
        called = 0

        def _never(_batch, _alerts):
            nonlocal called
            called += 1
            return {"status": "no_change"}

        mon = drift_monitor.ContinuousDriftMonitor(remediation_fn=_never)
        try:
            results = [mon.ingest_day(row) for row in stream]
        finally:
            mon.close()
        self.assertEqual(sum(r["alert_fired"] for r in results), 0)
        self.assertEqual(called, 0)

    def test_default_incidents_trigger_only_days_16_and_19(self):
        stream = drift_monitor.generate_microbatch_series(days=21)

        def _fake_rem(batch, _alerts):
            fault = (batch.get("injected_incident") or {}).get("fault")
            if fault == "upstream_pk_corruption":
                return {"status": "blocked", "culprit_node": "raw_orders", "llm_calls": 0, "worktree_opened": False}
            return {
                "status": "review", "culprit_node": "int_order_payments", "llm_calls": 1,
                "worktree_opened": True, "primary_passed": True, "holdout_passed": True,
            }

        mon = drift_monitor.ContinuousDriftMonitor(remediation_fn=_fake_rem)
        try:
            results = [mon.ingest_day(row) for row in stream]
        finally:
            mon.close()

        alert_days = [r["day_index"] for r in results if r["alert_fired"]]
        self.assertEqual(alert_days, [16, 19])
        self.assertEqual(results[15]["action"], "pr_ready")
        self.assertEqual(results[18]["action"], "blocked_upstream")
        self.assertEqual(results[18]["llm_calls"], 0)
        self.assertFalse(results[18]["worktree_opened"])

    def test_prefix_invariance_against_future_mutations(self):
        base = drift_monitor.generate_microbatch_series(days=21)
        mutated = copy.deepcopy(base)
        for row in mutated[17:]:
            row["paid_cents"] *= 10
            row["revenue_cents"] *= 10

        m1 = drift_monitor.ContinuousDriftMonitor()
        m2 = drift_monitor.ContinuousDriftMonitor()
        try:
            out1 = [m1.ingest_day(r) for r in base[:17]]
            out2 = [m2.ingest_day(r) for r in mutated[:17]]
        finally:
            m1.close()
            m2.close()
        self.assertEqual(
            [(r["date"], r["alert_fired"], r["alerts"]) for r in out1],
            [(r["date"], r["alert_fired"], r["alerts"]) for r in out2],
        )

    @unittest.skipUnless(RECORDED.is_file(), "examples/drift-monitor-run.json not generated yet")
    def test_recorded_monitor_schema_and_path_hygiene(self):
        text = RECORDED.read_text(encoding="utf-8")
        for forbidden in ("C:\\Users", "C:/Users", "AppData", "Temp\\"):
            self.assertNotIn(forbidden, text)
        data = json.loads(text)
        summary = data["summary"]
        self.assertEqual(summary["days_monitored"], 21)
        self.assertEqual(summary["false_alert_days"], 0)
        self.assertEqual(summary["false_edits"], 0)


@unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
class DriftMonitorIntegrationTests(unittest.TestCase):
    def test_end_to_end_21_day_monitor_with_real_dbt(self):
        report = drift_monitor.run_drift_monitor_demo(
            days=21,
            orders=500,
            propose_fn=lambda _ctx: {"sql": ORACLE_PAYMENT_SQL, "prompt_tokens": 120, "tokens": 50},
        )
        s = report["summary"]
        self.assertEqual(s["days_monitored"], 21)
        self.assertEqual(s["alerts_fired"], 2)
        self.assertEqual(s["true_positive_days"], 2)
        self.assertEqual(s["false_alert_days"], 0)
        self.assertEqual(s["repairs_verified"], 1)
        self.assertEqual(s["upstream_blocked"], 1)
        self.assertEqual(s["false_edits"], 0)
        self.assertEqual(s["total_llm_calls"], 1)
        self.assertEqual(s["worktrees_opened"], 1)

        by_day = {inc["day_index"]: inc for inc in report["incidents"]}
        self.assertEqual(by_day[16]["action"], "pr_ready")
        self.assertEqual(by_day[16]["culprit_node"], "int_order_payments")
        self.assertTrue(by_day[16]["primary_passed"])
        self.assertTrue(by_day[16]["holdout_passed"])
        self.assertIn("```diff", by_day[16]["pr_body"])
        self.assertEqual(by_day[19]["action"], "blocked_upstream")
        self.assertEqual(by_day[19]["culprit_node"], "raw_orders")
        self.assertEqual(by_day[19]["llm_calls"], 0)
        self.assertFalse(by_day[19]["worktree_opened"])


if __name__ == "__main__":
    unittest.main()
