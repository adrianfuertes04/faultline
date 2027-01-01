"""Check DuckDB queries offline or request a BigQuery dry-run estimate only."""
import argparse
from collections.abc import Iterable
import json
import re
from types import SimpleNamespace

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


DEFAULT_MAX_BYTES = 100 * 1024 * 1024
MONTHLY_FREE_BYTES = 1024**4  # https://cloud.google.com/bigquery/pricing


def transpile_duckdb_to_bigquery(
    sql: str, *, dataset: str | None = None, table_names: Iterable[str] | None = None,
) -> str:
    """Qualify unqualified physical inputs, leaving CTEs and other datasets alone."""
    # parse_one silently ignores subsequent statements in the pinned SQLGlot version.
    tokens = sqlglot.tokenize(sql, read="duckdb")
    if any(t.token_type == sqlglot.TokenType.SEMICOLON for t in tokens[:-1]):
        raise ValueError("Expected a single query")
    tree = sqlglot.parse_one(sql, read="duckdb")
    if not isinstance(tree, exp.Query):
        raise ValueError("Expected a single query")
    if dataset is not None:
        if not re.fullmatch(r"(?:[\w-]+\.)?\w+", dataset, re.ASCII):
            raise ValueError("Expected dataset or project.dataset")
        project, _, db = dataset.rpartition(".")
        names = None if table_names is None else {name.casefold() for name in table_names}
        for scope in traverse_scope(tree):
            ctes = {name.casefold() for name in scope.cte_sources}
            for table in scope.tables:
                name = table.name.casefold()
                if table.db or not isinstance(table.this, exp.Identifier) or name in ctes:
                    continue
                if names is not None and name not in names:
                    continue
                if project:
                    table.set("catalog", exp.to_identifier(project))
                table.set("db", exp.to_identifier(db))
                table.meta["quoted_table"] = True  # BigQuery quotes the whole path.

    # BigQuery's single-unit interval expects an integer expression.
    for interval in tree.find_all(exp.Interval):
        value = interval.this
        if isinstance(value, exp.Literal) and value.is_string and re.fullmatch(r"-?\d+", value.this):
            interval.set("this", exp.Literal.number(value.this))
    result = tree.sql(dialect="bigquery", unsupported_level=sqlglot.ErrorLevel.RAISE)
    sqlglot.parse_one(result, read="bigquery")
    return result


def verify_bigquery_transpilation(include_eval_v2: bool = True) -> dict:
    """Check syntax only. No credentials, uploaded fixtures or query execution."""
    from faultline.evaluation.benchmark_suite import ALL_SCENARIOS, validate_candidate_sql

    scenarios = list(ALL_SCENARIOS)
    if include_eval_v2:
        from faultline.evaluation.eval_v2 import EVAL_V2_SCENARIOS

        scenarios.extend(EVAL_V2_SCENARIOS)
    failures = []
    total = 0
    for scenario in scenarios:
        for field in ("source_sql", "reference_sql"):
            total += 1
            try:
                sql = validate_candidate_sql(scenario, getattr(scenario, field))
                transpile_duckdb_to_bigquery(sql, dataset="faultline", table_names=scenario.seeds)
            except (ValueError, sqlglot.errors.SqlglotError) as exc:
                failures.append({"scenario": scenario.id, "field": field, "error": str(exc)})
    passed = total - len(failures)
    return {"total_queries": total, "transpiled_ok": passed, "failures": failures,
            "pass_rate": passed / total if total else 0.0}


def dry_run_cost_guard(
    sql: str, *, project_id: str, max_bytes_billed: int = DEFAULT_MAX_BYTES, client=None,
) -> dict:
    """Estimate one query's share of the monthly allowance, without tracking prior usage."""
    if max_bytes_billed <= 0:
        raise ValueError("max_bytes_billed must be positive")
    options = dict(dry_run=True, use_query_cache=False, maximum_bytes_billed=max_bytes_billed)
    if client is None:
        try:
            from google.cloud import bigquery
        except ImportError as exc:
            raise RuntimeError("Install google-cloud-bigquery for --live-dry-run") from exc
        client = bigquery.Client(project=project_id)
        config = bigquery.QueryJobConfig(**options)
    else:
        config = SimpleNamespace(**options)
    processed = client.query(sql, job_config=config).total_bytes_processed
    if processed is None or processed < 0:
        raise ValueError("BigQuery did not return a valid byte estimate")
    return {"total_bytes_processed": processed, "within_guard": processed <= max_bytes_billed,
            "max_bytes_billed": max_bytes_billed,
            "estimated_free_tier_pct": 100 * processed / MONTHLY_FREE_BYTES}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify-transpilation", action="store_true")
    mode.add_argument("--live-dry-run", action="store_true", help="Estimate --sql with BigQuery")
    parser.add_argument("--project-id")
    parser.add_argument("--sql", help="BigQuery SQL for --live-dry-run")
    parser.add_argument("--max-bytes-billed", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.live_dry_run:
        if not args.project_id or not args.sql:
            parser.error("--live-dry-run requires --project-id and --sql")
        try:
            report = dry_run_cost_guard(args.sql, project_id=args.project_id,
                                        max_bytes_billed=args.max_bytes_billed)
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(report, indent=2))
        return int(not report["within_guard"])
    report = verify_bigquery_transpilation()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"BigQuery transpilation: {report['transpiled_ok']}/{report['total_queries']} "
              f"({report['pass_rate']:.1%})")
        for failure in report["failures"]:
            print(f"{failure['scenario']} {failure['field']}: {failure['error']}")
    return int(bool(report["failures"]))


if __name__ == "__main__":
    raise SystemExit(main())
