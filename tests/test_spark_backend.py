"""Spark SQL and reporting tests run even when the optional JVM stack is absent."""
import json
import unittest
from unittest.mock import patch

import sqlglot
from sqlglot import exp

from faultline.evaluation import benchmark_suite as suite
from faultline.backends import spark as spark_backend


def assert_coverage(test, report):
    cases = report["cases"]
    test.assertEqual(report["total_checks"], 32)
    test.assertEqual({c["family"] for c in cases if c["category"] == "repair"}, set(suite.FAMILIES))
    test.assertEqual({c["category"] for c in cases}, set(suite.STATUS))
    test.assertEqual({c["split"] for c in cases}, {"train", "test"})
    test.assertEqual({c["variant"] for c in cases}, {"source_sql", "reference_sql"})
    test.assertEqual({failure.split()[-1] for c in cases for failure in c["spark"]["source_failures"]},
                     {"relationships", "not_null", "unique"})


class SparkSqlTests(unittest.TestCase):
    def test_all_scenario_queries(self):
        self.assertEqual(len(suite.ALL_SCENARIOS), 64)
        for scenario in suite.ALL_SCENARIOS:
            for variant in ("source_sql", "reference_sql"):
                with self.subTest(scenario=scenario.id, variant=variant):
                    sql = spark_backend.transpile_to_spark_sql(getattr(scenario, variant), set(scenario.seeds))
                    self.assertNotIn("{", sql)
                    tree = sqlglot.parse_one(sql, read="spark")
                    self.assertIsInstance(tree, exp.Select)
                    self.assertIsNone(tree.find(exp.Qualify))

    def test_sql_allowlist(self):
        for sql in (
            "drop table t", "create table t as select 1", "delete from t", "update t set x = 1",
            "insert into t select * from t", "copy t to 'file'", "attach 'file' as db",
            "select * from t;", "select * from t; select 1", "select * from t -- comment",
            "select * from other", "select * from db.t", "select * from t join read_csv('x') on true",
            "select * from t anti join private on true", "select * from t semi join private on true",
            "select * from secret where 1 in (with secret as (select * from t) select 1 from secret)",
            "with t as (select * from t) select * from t",
            "select * from {{ ref('unknown') }}", "select * from {{ ref('t') | upper }}",
            "select * from t {% if x %}", "select * from t {{ run_query('drop table t') }}",
            "select arbitrary(1) from t", "select * from t limit 1", "select 1",
        ):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                spark_backend.transpile_to_spark_sql(sql, ("t",))

    def test_qualify_keeps_rank_private(self):
        sql = spark_backend.transpile_to_spark_sql(
            "select * from {{ ref('events') }} qualify row_number() over "
            "(partition by id order by posted_at desc, seq desc) = 1", ("events",))
        tree = sqlglot.parse_one(sql, read="spark")
        self.assertIsNone(tree.find(exp.Qualify))
        self.assertIsNotNone(tree.find(exp.Subquery).find(exp.RowNumber))
        self.assertIsNotNone(tree.args["where"])
        self.assertIsNotNone(tree.find(exp.Struct))
        self.assertTrue(tree.expressions[0].is_star)
        self.assertTrue(tree.expressions[0].table)

    def test_null_safe_cast_interval(self):
        sql = spark_backend.transpile_to_spark_sql(
            "select cast(coalesce(amount, 0) as double) as total, "
            "posted_at + interval '1 day' as tomorrow from t where a is distinct from b", {"t"})
        tree = sqlglot.parse_one(sql, read="spark")
        for kind in (exp.Coalesce, exp.Cast, exp.Interval, exp.NullSafeNEQ):
            self.assertIsNotNone(tree.find(kind))

    def test_qualify_with_additional_predicate(self):
        sql = spark_backend.transpile_to_spark_sql(
            "select distinct * from events e qualify row_number() over "
            "(partition by id order by seq desc) = 1 and e.active = true", {"events"})
        tree = sqlglot.parse_one(sql, read="spark")
        self.assertIsNotNone(tree.args["distinct"])
        inner = tree.find(exp.Subquery).this
        self.assertIsNone(inner.args.get("distinct"))
        for column in tree.args["where"].find_all(exp.Column):
            self.assertFalse(column.table)
            self.assertIn(column.name, inner.named_selects)

    def test_availability(self):
        status = spark_backend.spark_available()
        self.assertEqual(set(status), {"pyspark_installed", "java_available", "ready"})
        self.assertTrue(all(isinstance(value, bool) for value in status.values()))
        self.assertEqual(status["ready"], status["pyspark_installed"] and status["java_available"])
        with patch.object(spark_backend, "find_spec", return_value=None), patch("shutil.which", return_value=None):
            self.assertFalse(spark_backend.spark_available()["ready"])

    def test_rejects_missing_seed_before_starting_spark(self):
        scenario = suite.ALL_SCENARIOS[0]
        with patch.object(spark_backend, "create_local_spark") as start:
            report = spark_backend.verify_candidate_spark(scenario, "select * from " + next(iter(scenario.seeds)))
            start.assert_not_called()
        self.assertFalse(report["valid_sql"])
        self.assertIn("validation", report["errors"])

    def test_scale_queries_parse(self):
        self.assertEqual(len(spark_backend._SCALE_SQL), 3)
        for name, sql in spark_backend._SCALE_SQL.items():
            with self.subTest(query=name):
                rendered = spark_backend.transpile_to_spark_sql(sql, spark_backend.warehouse_scale.RAW_TABLES)
                self.assertIsNone(sqlglot.parse_one(rendered, read="spark").find(exp.Qualify))


class ReportingTests(unittest.TestCase):
    @staticmethod
    def stub(scenario, sql, spark):
        return dict(suite.verify_candidate_duckdb(scenario, sql), engine="pyspark", elapsed_ms=1.0)

    def test_balanced_parity_and_markdown(self):
        with patch.object(spark_backend, "verify_candidate_spark", side_effect=self.stub) as stub:
            report = spark_backend.compare_duckdb_vs_spark_parity(limit=16, spark=object())
        self.assertEqual(stub.call_count, 32)
        assert_coverage(self, report)
        self.assertEqual(report["matched_checks"], 32)
        self.assertEqual(report["parity_rate"], 1.0)
        self.assertGreater(report["duckdb_total_ms"], 0)
        self.assertGreater(report["spark_total_ms"], 0)
        markdown = spark_backend.format_parity_markdown(json.loads(json.dumps(report)))
        for text in ("DuckDB", "PySpark", "32/32", "100.0%", report["cases"][0]["scenario_id"]):
            self.assertIn(text, markdown)

    def test_disagreements_even_when_both_reject(self):
        scenario = suite.ALL_SCENARIOS[0]

        def mismatch(scenario, sql, spark):
            result = self.stub(scenario, sql, spark)
            if sql == scenario.source_sql:
                result.update(holdout_passed=True, source_failures=["initial: unexpected failure"])
            return result

        with patch.object(spark_backend, "verify_candidate_spark", side_effect=mismatch):
            report = spark_backend.compare_duckdb_vs_spark_parity([scenario], spark=object())
        self.assertEqual(report["parity_rate"], 0.5)
        self.assertEqual(report["matched_checks"], 1)
        self.assertEqual(report["cases"][0]["mismatches"], ["holdout_passed", "source_failures"])
        self.assertIn("holdout_passed", spark_backend.format_parity_markdown(report))


@unittest.skipUnless(spark_backend.spark_available()["ready"], "PySpark + Java required")
class SparkIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spark = spark_backend.create_local_spark()
        cls.addClassCleanup(cls.spark.stop)

    def test_parity(self):
        report = spark_backend.compare_duckdb_vs_spark_parity(limit=16, spark=self.spark)
        self.assertEqual(report["parity_rate"], 1.0, [c for c in report["cases"] if not c["matched"]])
        assert_coverage(self, report)

    def test_scale(self):
        report = spark_backend.benchmark_duckdb_vs_spark_scale(n_orders=20_000, spark=self.spark)
        self.assertEqual(report["n_orders"], 20_000)
        self.assertEqual(report["parity_rate"], 1.0, report)
        self.assertEqual(len(report["queries"]), 3)
        for query in report["queries"]:
            self.assertTrue(query["duckdb_rows"])
            self.assertEqual(query["duckdb_rows"], query["spark_rows"])
            self.assertGreater(query["duckdb_ms"], 0)
            self.assertGreater(query["spark_ms"], 0)


if __name__ == "__main__":
    unittest.main()
