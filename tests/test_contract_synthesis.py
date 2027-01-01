"""Tests for AST-based dbt regression contract synthesis and mutation verification."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from faultline.repair import contracts as contract_synthesis
from faultline.evaluation import warehouse_scale

ROOT = Path(__file__).resolve().parents[1]
REPORT_PATH = ROOT / "examples" / "contract-synthesis-report.json"
MODELS_DIR = warehouse_scale.PROJECT / "models"


class ContractSqlValidationTests(unittest.TestCase):
    def test_no_heavy_imports(self) -> None:
        # Check a fresh process, independent of optional integrations loaded by other tests.
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "import sys, faultline.repair.contracts; "
                "bad = {'mcp', 'langgraph', 'torch', 'peft', 'faultline.agents.tools'} & sys.modules.keys(); "
                "assert not bad, bad",
            ],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_accepts_valid_readonly_ref_queries(self) -> None:
        valid_queries = [
            "select order_id, count(*) as row_count from {{ ref('stg_orders') }} group by order_id having count(*) > 1",
            (
                "with expected as (select customer_id, tier from {{ ref('stg_customers') }} where is_current = true), "
                "actual as (select customer_id, tier from {{ ref('dim_customers') }}) "
                "select * from expected except all select * from actual"
            ),
            (
                "with a as (select id, sum(v) / nullif(sum(w), 0) as r from {{ ref('src_a') }} group by id), "
                "b as (select id, r from {{ ref('mart_b') }}) "
                "select coalesce(a.id, b.id) as id from a full outer join b on a.id = b.id "
                "where (a.r is null) <> (b.r is null) or abs(a.r - b.r) > 1e-9"
            ),
            "select id from {{ ref('src_a') }} where x is distinct from y",
        ]
        for query in valid_queries:
            rendered = contract_synthesis.validate_contract_sql(query)
            self.assertIn("{{ ref(", rendered)
            self.assertNotIn(";", rendered)

    def test_rejects_semicolons_ddl_dml_forbidden_funcs_and_jinja(self) -> None:
        invalid_queries = [
            "select * from {{ ref('stg_orders') }};",
            "select * from {{ ref('stg_orders') }}; drop table stg_orders",
            "delete from {{ ref('stg_orders') }}",
            "update {{ ref('stg_orders') }} set order_cents = 0",
            "insert into {{ ref('stg_orders') }} values (1)",
            "drop table {{ ref('stg_orders') }}",
            "create table hacked as select * from {{ ref('stg_orders') }}",
            "select * from duckdb_tables()",
            "select * from read_parquet('secret.parquet')",
            "select * from read_csv('secret.csv')",
            "select * from pragma_database_list()",
            "select * from glob('*')",
            "select getenv('PATH') from {{ ref('stg_orders') }}",
            "select current_setting('threads') from {{ ref('stg_orders') }}",
            "select custom_udf(order_id) from {{ ref('stg_orders') }}",
            "select * from {{ source('raw', 'raw_orders') }}",
            "select * from {{ ref('stg_orders') }} where id = {{ var('x') }}",
            "{% if true %}select * from {{ ref('stg_orders') }}{% endif %}",
            "select * from {{ ref('stg_orders') }} {# comment #}",
            "select * from raw_orders",
            "select * from main.stg_orders",
            "select 1",
            "",
        ]
        for query in invalid_queries:
            with self.subTest(query=query):
                with self.assertRaises(ValueError):
                    contract_synthesis.validate_contract_sql(query)


class AstSynthesisTests(unittest.TestCase):
    def test_grouped_join_removed_pattern(self) -> None:
        fixed = (
            "select a.account_id, count(*) filter (where a.kind = 'charge') as charge_cnt, "
            "sum(a.cents) as total_cents "
            "from {{ ref('stg_ledger') }} a "
            "group by a.account_id"
        )
        broken = (
            "select a.account_id, count(*) filter (where a.kind = 'charge') as charge_cnt, "
            "sum(a.cents) as total_cents "
            "from {{ ref('stg_ledger') }} a "
            "join {{ ref('stg_lines') }} b using (account_id) "
            "group by a.account_id"
        )
        result = contract_synthesis.synthesize_regression_test(broken, fixed, "int_ledger_totals")
        self.assertTrue(result["validated"])
        self.assertEqual(result["pattern"], "join_removed_grain_preserved")
        self.assertEqual(result["model_name"], "int_ledger_totals")
        self.assertIn("actual_rows", result["sql"])
        self.assertIn("total_cents", result["sql"])
        self.assertIn("{{ ref('stg_ledger') }}", result["sql"])
        self.assertIn("{{ ref('int_ledger_totals') }}", result["sql"])
        self.assertEqual(result["sql"], contract_synthesis.validate_contract_sql(result["sql"]))

    def test_ungrouped_join_removed_pattern(self) -> None:
        fixed = "select u.user_id, u.email from {{ ref('stg_users') }} u"
        broken = (
            "select u.user_id, u.email from {{ ref('stg_users') }} u "
            "join {{ ref('stg_devices') }} d using (user_id)"
        )
        result = contract_synthesis.synthesize_regression_test(
            broken, fixed, "dim_users", key_column="user_id"
        )
        self.assertTrue(result["validated"])
        self.assertEqual(result["pattern"], "join_removed_grain_preserved")
        self.assertIn("HAVING", result["sql"].upper())
        self.assertIn("COUNT(*) > 1", result["sql"].upper())
        self.assertIn("{{ ref('dim_users') }}", result["sql"])

    def test_predicate_restored_pattern(self) -> None:
        fixed = (
            "select invoice_id, amount_cents from {{ ref('stg_invoices') }} "
            "where deleted_at is null"
        )
        broken = "select invoice_id, amount_cents from {{ ref('stg_invoices') }}"
        result = contract_synthesis.synthesize_regression_test(broken, fixed, "int_active_invoices")
        self.assertTrue(result["validated"])
        self.assertEqual(result["pattern"], "predicate_restored")
        self.assertIn("DELETED_AT IS NULL", result["sql"].upper())
        self.assertIn("EXCEPT ALL", result["sql"].upper())
        self.assertIn("{{ ref('stg_invoices') }}", result["sql"])
        self.assertIn("{{ ref('int_active_invoices') }}", result["sql"])

    def test_expression_changed_pattern_with_config_and_incremental(self) -> None:
        fixed = (
            "{{ config(materialized='incremental', unique_key='row_id') }}\n"
            "select row_id, posted_date, amount_cents from {{ ref('stg_entries') }}\n"
            "{% if is_incremental() %}\n"
            "where loaded_at >= (select max(loaded_at) from {{ this }})\n"
            "{% endif %}"
        )
        broken = (
            "{{ config(materialized='incremental', unique_key='row_id') }}\n"
            "select row_id, cast(loaded_at as date) as posted_date, amount_cents from {{ ref('stg_entries') }}\n"
            "{% if is_incremental() %}\n"
            "where loaded_at >= (select max(loaded_at) from {{ this }})\n"
            "{% endif %}"
        )
        result = contract_synthesis.synthesize_regression_test(broken, fixed, "int_entries_daily")
        self.assertTrue(result["validated"])
        self.assertEqual(result["pattern"], "expression_changed")
        self.assertIn("row_id", result["sql"])
        self.assertIn("posted_date", result["sql"])
        self.assertIn("IS DISTINCT FROM", result["sql"].upper())
        self.assertNotIn("{%", result["sql"])

    def test_aggregation_changed_pattern_expands_safe_divide(self) -> None:
        fixed = (
            "select region, {{ safe_divide('sum(profit)', 'sum(sales)') }} as profit_rate "
            "from {{ ref('int_sales') }} group by region"
        )
        broken = (
            "select region, avg({{ safe_divide('profit', 'sales') }}) as profit_rate "
            "from {{ ref('int_sales') }} group by region"
        )
        result = contract_synthesis.synthesize_regression_test(broken, fixed, "mart_region_profit")
        self.assertTrue(result["validated"])
        self.assertEqual(result["pattern"], "aggregation_changed")
        self.assertIn("NULLIF", result["sql"].upper())
        self.assertIn("ABS(", result["sql"].upper())
        self.assertNotIn("safe_divide", result["sql"])

    def test_rejects_identical_sql_and_undeclared_refs(self) -> None:
        sql = "select id, amount from {{ ref('stg_a') }}"
        with self.assertRaises(ValueError):
            contract_synthesis.synthesize_regression_test(sql, sql, "m_a")
        with self.assertRaises(ValueError):
            contract_synthesis.synthesize_regression_test(
                "select id, cast(x as date) as d from {{ ref('stg_a') }}",
                "select id, d from {{ ref('stg_a') }}",
                "m_a",
                upstream_refs=["stg_other"],
            )

    def test_synthesizes_all_four_enterprise_models(self) -> None:
        expected_patterns = {
            "int_payment_fanout": "join_removed_grain_preserved",
            "scd2_missing_current": "predicate_restored",
            "incremental_watermark_drift": "expression_changed",
            "mart_margin_unweighted": "aggregation_changed",
        }
        for fault, expected_pattern in expected_patterns.items():
            relative, before, after = warehouse_scale._SQL_FAULTS[fault]
            model_path = MODELS_DIR / relative
            fixed_sql = model_path.read_text(encoding="utf-8")
            broken_sql = fixed_sql.replace(before, after, 1)
            res = contract_synthesis.synthesize_regression_test(
                broken_sql, fixed_sql, model_path.stem
            )
            self.assertEqual(res["pattern"], expected_pattern, fault)
            self.assertTrue(res["validated"], fault)
            self.assertIn("FROM {{ ref(", res["sql"], fault)


class MutationGateLogicTests(unittest.TestCase):
    def test_accepts_non_vacuous_stable_contract(self) -> None:
        verdict = contract_synthesis.evaluate_mutation_gates(42, 0, 0)
        self.assertTrue(verdict["mutation_verified"])
        self.assertFalse(verdict["vacuous"])
        self.assertFalse(verdict["flaky"])
        self.assertIsNone(verdict["rejection_reason"])

    def test_rejects_vacuous_contract(self) -> None:
        verdict = contract_synthesis.evaluate_mutation_gates(0, 0, 0, broken_status="pass")
        self.assertFalse(verdict["mutation_verified"])
        self.assertTrue(verdict["vacuous"])
        self.assertEqual(verdict["rejection_reason"], "vacuous_contract")

    def test_rejects_flaky_primary_and_holdout_contracts(self) -> None:
        primary_flaky = contract_synthesis.evaluate_mutation_gates(10, 2, 0, fixed_status="fail")
        self.assertFalse(primary_flaky["mutation_verified"])
        self.assertTrue(primary_flaky["flaky"])
        self.assertEqual(primary_flaky["rejection_reason"], "flaky_on_primary")

        holdout_flaky = contract_synthesis.evaluate_mutation_gates(10, 0, 3, holdout_status="fail")
        self.assertFalse(holdout_flaky["mutation_verified"])
        self.assertTrue(holdout_flaky["flaky"])
        self.assertEqual(holdout_flaky["rejection_reason"], "flaky_on_holdout")


class RecordedReportTests(unittest.TestCase):
    def test_report_schema_metrics_and_no_path_leaks(self) -> None:
        self.assertTrue(REPORT_PATH.is_file(), f"Missing report: {REPORT_PATH}")
        raw = REPORT_PATH.read_text(encoding="utf-8")
        for forbidden in ("C:\\Users", "C:/Users", "AppData", "Temp\\", "Temp/"):
            self.assertNotIn(forbidden, raw, f"Local path leak detected: {forbidden}")

        report = json.loads(raw)
        self.assertEqual(report["total_faults"], 4)
        self.assertEqual(report["synthesized_count"], 4)
        self.assertEqual(report["mutation_verified_count"], 4)
        self.assertEqual(report["verification_rate"], 1.0)
        self.assertTrue(report["holdout_enabled"])
        self.assertEqual(len(report["contracts"]), 4)

        faults_seen = set()
        for entry in report["contracts"]:
            faults_seen.add(entry["fault"])
            self.assertTrue(entry["validated"])
            self.assertTrue(entry["mutation_verified"], entry["fault"])
            self.assertGreater(entry["broken_failures"], 0, entry["fault"])
            self.assertEqual(entry["fixed_failures"], 0, entry["fault"])
            self.assertEqual(entry["holdout_failures"], 0, entry["fault"])
            self.assertFalse(entry["vacuous"])
            self.assertFalse(entry["flaky"])
            self.assertIsNone(entry["rejection_reason"])
            contract_synthesis.validate_contract_sql(entry["sql"])

        self.assertEqual(faults_seen, set(warehouse_scale._SQL_FAULTS))


@unittest.skipUnless(shutil.which("dbt"), "dbt CLI required")
class DbtMutationIntegrationTests(unittest.TestCase):
    def test_real_dbt_mutation_verification(self) -> None:
        for fault in ("int_payment_fanout", "mart_margin_unweighted"):
            with self.subTest(fault=fault):
                result = contract_synthesis.verify_contract_mutation(fault, orders=500)
                self.assertTrue(result["mutation_verified"], result)
                self.assertGreater(result["broken_failures"], 0, result)
                self.assertEqual(result["fixed_failures"], 0, result)
                self.assertEqual(result["holdout_failures"], 0, result)


if __name__ == "__main__":
    unittest.main()
