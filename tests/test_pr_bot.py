"""Unit tests for pr_bot.py (runs in minimal requirements/base.txt environment)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from faultline.agents import pr_bot


def _sample_dag(statuses: dict[str, str]) -> dict:
    layers = {
        "raw_orders": ("raw", "seed"),
        "raw_payments": ("raw", "seed"),
        "stg_orders": ("staging", "model"),
        "stg_payments": ("staging", "model"),
        "int_order_payments": ("intermediate", "model"),
        "mart_daily_revenue": ("mart", "model"),
    }
    return {
        "nodes": [
            {
                "id": name,
                "name": name,
                "layer": layer,
                "resource_type": rtype,
                "status": statuses.get(name, "healthy"),
            }
            for name, (layer, rtype) in layers.items()
        ],
        "edges": [
            {"source": "raw_orders", "target": "stg_orders"},
            {"source": "raw_payments", "target": "stg_payments"},
            {"source": "stg_orders", "target": "int_order_payments"},
            {"source": "stg_payments", "target": "int_order_payments"},
            {"source": "int_order_payments", "target": "mart_daily_revenue"},
        ],
    }


class PrBotTests(unittest.TestCase):
    def test_render_mermaid_dag_highlights_all_node_statuses(self):
        dag = _sample_dag({
            "raw_orders": "source_corrupted",
            "raw_payments": "healthy",
            "stg_orders": "downstream_impacted",
            "stg_payments": "healthy",
            "int_order_payments": "culprit",
            "mart_daily_revenue": "downstream_impacted",
        })
        mermaid = pr_bot.render_mermaid_dag(dag)
        self.assertTrue(mermaid.startswith("flowchart LR"))
        self.assertIn("raw_orders --> stg_orders", mermaid)
        self.assertIn("int_order_payments --> mart_daily_revenue", mermaid)
        self.assertIn("classDef healthy", mermaid)
        self.assertIn("classDef culprit", mermaid)
        self.assertIn("classDef downstream_impacted", mermaid)
        self.assertIn("classDef source_corrupted", mermaid)
        self.assertIn("class int_order_payments culprit;", mermaid)
        self.assertIn("class raw_orders source_corrupted;", mermaid)
        self.assertIn("class stg_orders,mart_daily_revenue downstream_impacted;", mermaid)
        self.assertIn("class raw_payments,stg_payments healthy;", mermaid)

    def test_format_verified_repair_pr_body(self):
        report = {
            "status": "review",
            "fault": "int_fanout",
            "culprit_node": "int_order_payments",
            "culprit_type": "model",
            "recommended_action": "repair",
            "confidence": 0.99,
            "evidence": [
                "Earliest DuckDB invariant divergence: Join/grain fanout in 'int_order_payments'",
                "AST anti-pattern in 'int_order_payments': direct join to 'stg_payments' without pre-aggregation",
            ],
            "column_lineage": [
                {"model": "mart_daily_revenue", "column": "booked_cents"},
                {"model": "int_order_payments", "column": "booked_cents"},
                {"model": "stg_orders", "column": "order_cents"},
                {"model": "raw_orders", "column": "order_cents"},
            ],
            "dag_graph": _sample_dag({
                "int_order_payments": "culprit",
                "mart_daily_revenue": "downstream_impacted",
            }),
            "before": {
                "tests": {
                    "unique_int_order_payments_order_id": 3,
                    "int_bookings_reconcile": 1,
                    "mart_bookings_reconcile": 3,
                    "mart_paid_reconcile": 0,
                }
            },
            "after": {
                "tests": {
                    "unique_int_order_payments_order_id": 0,
                    "int_bookings_reconcile": 0,
                    "mart_bookings_reconcile": 0,
                    "mart_paid_reconcile": 0,
                }
            },
            "holdout": {
                "tests": {
                    "unique_int_order_payments_order_id": 0,
                    "mart_bookings_reconcile": 0,
                    "mart_paid_reconcile": 0,
                }
            },
            "patch": "--- a/models/int_order_payments.sql\n+++ b/models/int_order_payments.sql\n@@ -1,2 +1,5 @@\n+with payments_by_order as (\n+  select order_id, sum(amount_cents) as paid_cents from {{ ref('stg_payments') }} group by order_id\n+)\n",
            "telemetry": {
                "model_key": "qwen-1.5b",
                "model_label": "Qwen2.5-Coder 1.5B",
                "prompt_tokens": 512,
                "completion_tokens": 96,
                "decoding_ms": 4200,
                "duration_ms": 11500,
            },
        }

        body = pr_bot.format_pr_body(report)
        self.assertIn("Faultline Verified dbt Repair", body)
        self.assertIn("`int_order_payments`", body)
        self.assertIn("```mermaid", body)
        self.assertIn("class int_order_payments culprit;", body)
        self.assertIn("### Before / After dbt Checks", body)
        self.assertIn("| `mart_bookings_reconcile` | FAIL (3 rows) | PASS (0) |", body)
        self.assertIn("```diff", body)
        self.assertIn("with payments_by_order as (", body)
        self.assertIn("### Holdout Verification Proof", body)
        self.assertIn("3/3 checks passed", body)
        self.assertIn("### Telemetry & Cost", body)
        self.assertIn("`512`", body)
        self.assertIn("`96`", body)
        self.assertIn("$0.00007", body)
        self.assertIn("`mart_daily_revenue.booked_cents`", body)

    def test_format_upstream_blocked_incident_comment(self):
        report = {
            "status": "blocked",
            "fault": "raw_source_duplicate",
            "culprit_node": "raw_orders",
            "culprit_type": "seed",
            "recommended_action": "block_upstream",
            "confidence": 0.98,
            "evidence": [
                "Upstream seed 'raw_orders' failed dbt tests: unique_raw_orders_order_id",
                "Duplicate primary key in seed 'raw_orders': 9 rows for 8 distinct 'order_id' values",
            ],
            "dag_graph": _sample_dag({
                "raw_orders": "source_corrupted",
                "stg_orders": "downstream_impacted",
                "int_order_payments": "downstream_impacted",
                "mart_daily_revenue": "downstream_impacted",
            }),
            "before": {
                "tests": {
                    "unique_raw_orders_order_id": 1,
                }
            },
            "telemetry": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "decoding_ms": 0,
            },
        }

        title = pr_bot.format_pr_title(report)
        body = pr_bot.format_pr_body(report)
        self.assertIn("Upstream source incident", title)
        self.assertIn("Repair Blocked", body)
        self.assertIn("`raw_orders`", body)
        self.assertIn("`0` false edits", body)
        self.assertIn("class raw_orders source_corrupted;", body)
        self.assertNotIn("```diff", body)
        self.assertIn("$0.00000", body)

    def test_cli_dry_run_and_live_token_guard(self):
        report = {
            "status": "blocked",
            "fault": "raw_source_duplicate",
            "culprit_node": "raw_orders",
            "culprit_type": "seed",
            "recommended_action": "block_upstream",
            "confidence": 0.98,
            "evidence": ["Duplicate order_id in raw_orders"],
            "dag_graph": _sample_dag({"raw_orders": "source_corrupted"}),
        }
        with tempfile.TemporaryDirectory(prefix="faultline_prbot_") as tmp:
            rep_path = Path(tmp) / "report.json"
            out_path = Path(tmp) / "preview.md"
            rep_path.write_text(json.dumps(report), encoding="utf-8")

            with patch.object(pr_bot.requests, "post", side_effect=AssertionError("Must not call HTTP in dry-run")):
                rc = pr_bot.main(["--report", str(rep_path), "--dry-run", "--output", str(out_path)])
            self.assertEqual(rc, 0)
            content = out_path.read_text(encoding="utf-8")
            self.assertIn("Repair Blocked", content)
            self.assertIn("```mermaid", content)

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                pr_bot.create_github_pr(report, repo="owner/repo", head="fix/branch", dry_run=False)

    def test_format_pr_body_includes_optional_blast_radius_and_contract(self):
        report = {
            "status": "review",
            "fault": "int_payment_fanout",
            "culprit_node": "int_order_payments",
            "culprit_type": "model",
            "recommended_action": "repair",
            "confidence": 1.0,
            "patch": "--- a/x.sql\n+++ b/x.sql\n@@ -1 +1 @@\n-a\n+b\n",
            "blast_radius": {
                "culprit_node": "int_order_payments",
                "models_count": 2,
                "summary": {
                    "culprit_repaired": 1,
                    "downstream_corrected": 1,
                    "unaffected_clean": 0,
                    "unexpected_regressions": 0,
                    "total_rows_changed": 12,
                    "selected_backfill_models": 2,
                    "bigquery_price_usd_per_tb": 6.25,
                    "estimated_backfill_scan_bytes": 1024,
                    "estimated_backfill_bq_cost_usd": 0.00000001,
                    "estimated_full_warehouse_scan_bytes": 2048,
                    "estimated_full_warehouse_bq_cost_usd": 0.00000002,
                    "scan_savings_vs_full_rebuild_pct": 50.0,
                },
                "models": [
                    {
                        "name": "int_order_payments",
                        "layer": "intermediate",
                        "classification": "culprit_repaired",
                        "rows_before": 10,
                        "rows_after": 8,
                        "row_delta": -2,
                        "rows_changed": 10,
                        "kpi_deltas": {"paid_cents": {"sum_before": 200, "sum_after": 100, "delta": -100, "pct_change": -50.0}},
                        "estimated_scan_bytes": 512,
                        "estimated_bq_cost_usd": 0.000000005,
                    },
                ],
            },
            "synthesized_contract": {
                "test_name": "contract_int_order_payments_grain",
                "pattern": "join_removed_grain_preserved",
                "broken_failures": 14,
                "fixed_failures": 0,
                "holdout_failures": 0,
                "mutation_verified": True,
                "sql": "select order_id from {{ ref('int_order_payments') }} group by order_id having count(*) > 1",
            },
        }
        body = pr_bot.format_pr_body(report)
        self.assertIn("### Blast Radius & KPI Impact", body)
        self.assertIn("int_order_payments", body)
        self.assertIn("### Synthesized Regression Contract", body)
        self.assertIn("contract_int_order_payments_grain", body)
        self.assertIn("broken `14` failures", body)
        self.assertIn("```sql", body)


if __name__ == "__main__":
    unittest.main()
