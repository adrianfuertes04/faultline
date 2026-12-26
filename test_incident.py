import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import incident


class IncidentTests(unittest.TestCase):
    def test_rollup_requires_fanout_evidence(self):
        state = dict(tests={"bookings_reconcile": 2}, booked=400, expected_booked=300,
                     events=4, orders_with_payments=3)
        self.assertTrue(incident.supports_rollup(state))
        self.assertFalse(incident.supports_rollup(dict(state, events=3)))
        self.assertFalse(incident.supports_rollup(dict(state, booked=200)))
        self.assertFalse(incident.supports_rollup(dict(state, tests={"payments_reconcile": 2})))

    def test_projection_is_limited_to_checkout_sources(self):
        for sql in [
            "SELECT * FROM orders",
            "SELECT o.channel FROM orders o JOIN customers c ON o.order_id=c.id",
            "SELECT o.channel FROM other.orders o JOIN payments p ON o.order_id=p.order_id",
            "SELECT 1; SELECT 2",
            "SELECT '{{ variable }}' FROM orders o JOIN payments p ON o.order_id=p.order_id",
        ]:
            with self.assertRaises(ValueError):
                incident.as_model(sql)

    def test_healthy_model_skips_inference(self):
        generate = Mock()
        with patch("incident.build", return_value={"affected": []}):
            report = incident.investigate(incident.PROJECT, generate)
        generate.assert_not_called()
        self.assertEqual(report["status"], "no_change")

    def test_model_refs(self):
        proposal = "SELECT o.channel FROM orders o LEFT JOIN payments p ON o.order_id=p.order_id"
        model = incident.as_model(proposal)
        self.assertIn("{{ ref('orders') }}", model)
        self.assertIn("{{ ref('payments') }}", model)

    def test_failed_holdout_cannot_produce_a_patch(self):
        before = {"affected": ["model.checkout.channel_revenue"]}
        after = {"affected": []}
        proposal = {"sql": "SELECT o.channel FROM orders o JOIN payments p ON o.order_id=p.order_id"}
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            model = project / incident.MODEL
            model.parent.mkdir()
            model.write_text("SELECT invalid")
            with patch("incident.build", side_effect=[before, after, before]), patch("incident.holdout"):
                with self.assertRaisesRegex(RuntimeError, "holdout"):
                    incident.investigate(project, lambda _: proposal)

    def test_verified_recording(self):
        report = json.loads(incident.RECORDING.read_text(encoding="utf-8"))
        self.assertIn("| Holdout | 12600 | 12600 | 8000 | 0 |", incident.summary(report))
        self.assertGreater(report["before"]["booked"], report["before"]["expected_booked"])
        for snapshot in [report["after"], report["holdout"]]:
            self.assertEqual(snapshot["booked"], snapshot["expected_booked"])
            self.assertFalse(any(snapshot["tests"].values()))
        self.assertEqual(report["after"]["paid"], report["before"]["paid"])
