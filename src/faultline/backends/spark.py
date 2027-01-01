"""Optional local PySpark verifier and DuckDB parity/latency benchmarks."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import csv
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from time import perf_counter

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.transforms import eliminate_qualify

from faultline.evaluation import benchmark_suite as suite
from faultline.evaluation import warehouse_scale


def spark_available() -> dict:
    try:
        installed = find_spec("pyspark") is not None
    except (ImportError, ValueError, OSError):
        installed = False
    home = os.environ.get("JAVA_HOME")
    java = shutil.which("java", path=str(Path(home) / "bin") if home else None) is not None
    return dict(pyspark_installed=installed, java_available=java, ready=installed and java)


def _validated_select(sql, tables):
    """Apply the benchmark's expression policy, including Spark null-safe comparisons."""
    def resolve(match):
        if match[2] not in tables:
            raise ValueError(f"Unknown ref: {match[2]}")
        return match[2]

    if not isinstance(sql, str) or not 1 <= len(sql) <= 2400:
        raise ValueError("Expected 1-2400 characters of SQL")
    sql = suite._REF.sub(resolve, sql)
    if any(token in sql for token in ("{", "}", ";", "--", "/*", "\x00")):
        raise ValueError("Unexpected template, comment or statement delimiter")
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one SELECT")
    tree = statements[0]
    allowed = suite._ALLOWED | {"nullsafeeq", "nullsafeneq"}
    for node in tree.walk():
        if node.key not in allowed or node.comments:
            raise ValueError(f"Unsupported SQL operation: {node.key}")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise ValueError("Recursive CTEs are forbidden")
        if isinstance(node, exp.CTE) and node.alias.lower() in tables:
            raise ValueError("CTE shadows a seed")
        if isinstance(node, exp.Table) and (len(node.parts) != 1 or not isinstance(node.this, exp.Identifier)):
            raise ValueError("Expected an unqualified table name")
    if tree.args.get("order"):
        raise ValueError("Top-level ORDER BY is forbidden")

    # Check every relation in its own scope, including SEMI/ANTI join inputs.
    used, checked = set(), set()
    for scope in traverse_scope(tree):
        ctes = {name.lower() for name in scope.cte_sources}
        for relation in scope.tables:
            checked.add(id(relation))
            name = relation.name.lower()
            if name in tables:
                used.add(name)
            elif name not in ctes:
                raise ValueError(f"Out-of-scope table: {name}")
    if not used or any(id(table) not in checked for table in tree.find_all(exp.Table)):
        raise ValueError("Expected a query on the allowed tables")
    return tree, used


def _rewrite_qualify(tree):
    for select in reversed(list(tree.find_all(exp.Select))):
        if not select.args.get("qualify"):
            continue
        # SQLGlot moves window expressions into the inner SELECT. Pack each
        # star before exposing it again so the generated rank never leaks.
        parent, key, index = select.parent, select.arg_key, select.index
        outer = eliminate_qualify(select)
        # DISTINCT is evaluated after QUALIFY, without the window helpers.
        outer.set("distinct", select.args.pop("distinct", None))
        for i, projection in enumerate(outer.expressions):
            if projection.is_star:
                name = f"_faultline_row_{i}"
                star = select.expressions[i]
                star.replace(exp.alias_(exp.Struct(expressions=[star.copy()]), name))
                projection.replace(exp.Column(this=exp.Star(), table=exp.to_identifier(name)))
        # The outer WHERE cannot see input aliases or fields inside a
        # packed star. Pass such predicates through private projections.
        for i, column in enumerate(outer.args["where"].find_all(exp.Column)):
            if column.table or column.name not in select.named_selects:
                alias = f"_faultline_filter_{i}"
                select.append("expressions", exp.alias_(column.copy(), alias))
                column.replace(exp.column(alias))
        if parent is None:
            tree = outer
        else:
            parent.set(key, outer, index=index)
    return tree


def transpile_to_spark_sql(sql: str, allowed_tables: set[str] | tuple[str, ...]) -> str:
    return _transpile(sql, {name.lower() for name in allowed_tables}, require_all=False)


def _transpile(sql, tables, *, require_all=True):
    try:
        tree, used = _validated_select(sql, tables)
        if require_all and used != tables:
            raise ValueError("Model must use all scenario seeds")
        rendered = _rewrite_qualify(tree).sql(dialect="spark", unsupported_level=sqlglot.ErrorLevel.RAISE)
        parsed = sqlglot.parse(rendered, read="spark")
        if len(parsed) != 1 or not isinstance(parsed[0], exp.Select) or parsed[0].find(exp.Qualify):
            raise ValueError("Expected one Spark-compatible SELECT")
        return rendered
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(str(exc)) from exc


def create_local_spark(app_name="faultline-spark-validator"):
    if not spark_available()["ready"]:
        raise RuntimeError("PySpark and Java are required. Install requirements/spark.txt and Java 17.")
    from pyspark.sql import SparkSession

    return (SparkSession.builder.master("local[2]").appName(app_name)
            .config("spark.sql.shuffle.partitions", "4")
            .config("spark.ui.enabled", "false")
            .config("spark.sql.session.timeZone", "UTC")
            .getOrCreate())


@contextmanager
def _session(spark):
    if spark is not None:
        yield spark
        return
    local = create_local_spark()
    try:
        yield local
    finally:
        local.stop()


def _isolated_session(spark):
    # Share the JVM, isolate temp views and settings from the caller.
    session = spark.newSession()
    session.conf.set("spark.sql.session.timeZone", "UTC")
    session.conf.set("spark.sql.shuffle.partitions", "4")
    return session


def _load_views(session, scenario, fixtures):
    from pyspark.sql import functions as F

    if fixtures.keys() != scenario.seeds.keys():
        raise ValueError("Fixture tables differ from initial seeds")
    frames = {}
    for table, content in fixtures.items():
        if not re.fullmatch("[a-z][a-z0-9_]*", table):
            raise ValueError("Invalid table name")
        schema = suite._schema(scenario.seeds[table])
        header, *rows = csv.reader(io.StringIO(content))
        if header != list(schema) or any(len(row) != len(header) for row in rows):
            raise ValueError(f"Schema drift in {table}")
        # Keep tiny CSV fixtures in the JVM as constant rows. Casting there
        # also avoids Python's local-time conversion of naive timestamps.
        types = {"varchar": "string", "timestamp": "timestamp_ntz"}
        records = [F.struct(*(F.lit(value or None).cast(types.get(kind, kind)).alias(name)
                              for (name, kind), value in zip(schema.items(), row))) for row in rows]
        frame = session.range(1).select(F.inline(F.array(*records)))
        frame.createOrReplaceTempView(table)
        frames[table] = frame
    return frames


def _source_failures(frames, checks):
    from pyspark.sql import functions as F

    failures = []
    for check in checks:
        table, col, kind = check["table"], check["column"], check["check"]
        frame = frames[table]
        if kind == "unique":
            invalid = (frame.where(F.col(col).isNotNull()).groupBy(col)
                       .agg(F.count("*").alias("_count")).where(F.col("_count") > 1))
        elif kind == "not_null":
            invalid = frame.where(F.col(col).isNull())
        elif kind == "relationships":
            parent = frames[check["ref_table"]].select(F.col(check["ref_column"]).alias(col))
            invalid = frame.where(F.col(col).isNotNull()).join(parent, col, "left_anti")
        else:
            raise ValueError(f"Unknown check: {kind}")
        if not invalid.isEmpty():
            failures.append(f"{table}.{col} failed {kind}")
    return failures


def _compare(session, candidate, reference):
    oracle = session.sql(reference)
    expected = oracle.collect()
    actual = session.sql(candidate)
    if [c.lower() for c in actual.columns] != [c.lower() for c in oracle.columns]:
        return "Output columns differ from contract"
    if not suite._same_rows(actual.take(len(expected) + 1), expected):
        return "Output rows differ from oracle"
    return ""


def verify_candidate_spark(scenario, candidate_sql, spark=None) -> dict:
    started = perf_counter()
    report = dict(passed=False, initial_passed=False, holdout_passed=False,
                  source_failures=[], errors={}, valid_sql=False, engine="pyspark", transpiled_sql="")
    stage = "validation"
    try:
        tables = set(scenario.seeds)
        candidate = _transpile(candidate_sql, tables)
        reference = _transpile(scenario.reference_sql, tables)
        report["transpiled_sql"] = candidate
        report["valid_sql"] = True
        with _session(spark) as root:
            session = _isolated_session(root)
            for stage, fixtures in (("initial", scenario.seeds), ("holdout", scenario.holdout_seeds)):
                frames = _load_views(session, scenario, fixtures)
                failures = _source_failures(frames, scenario.source_checks)
                if failures:
                    report["source_failures"].extend(f"{stage}: {failure}" for failure in failures)
                    report["errors"][stage] = "Upstream data failed source checks"
                    continue
                error = _compare(session, candidate, reference)
                if error:
                    report["errors"][stage] = error
                else:
                    report[stage + "_passed"] = True
    except Exception as exc:
        # PySpark and Py4J exceptions are optional dependencies. Never return
        # a holdout query plan, which can include the hidden fixture values.
        report["errors"][stage] = str(exc)[:300] if stage != "holdout" else "Holdout execution failed"
        report["valid_sql"] = False
    report["passed"] = report["initial_passed"] and report["holdout_passed"]
    report["elapsed_ms"] = _elapsed(started)
    return report


def _elapsed(started):
    return round((perf_counter() - started) * 1000, 3)


def _sample(scenarios, limit):
    pool = list(scenarios)
    if limit is None or limit >= len(pool):
        return pool
    if limit < 1:
        raise ValueError("limit must be positive")
    # Alternate splits for the repair families. Include three source controls
    # in inventory order to exercise orphan, duplicate and null keys.
    chosen = []
    if 4 <= limit < len(suite.FAMILIES) + 3:
        # With fewer than 13 slots a control can represent its family too.
        for category in ("control_healthy", "control_source", "control_ambiguous"):
            options = [s for s in pool if s.category == category]
            if options:
                used = {s.family for s in chosen}
                chosen.append(next((s for s in options if s.family not in used), options[0]))
    for i, family in enumerate(suite.FAMILIES):
        if any(s.family == family for s in chosen):
            continue
        options = [s for s in pool if s.category == "repair" and s.family == family]
        if options:
            split = ("train", "test")[i % 2]
            chosen.append(next((s for s in options if s.split == split), options[0]))
    for category in ("control_healthy", "control_source", "control_ambiguous",
                     "control_source", "control_source", "control_healthy"):
        match = next((s for s in pool if s.category == category and s not in chosen), None)
        if match:
            chosen.append(match)
    return (chosen + [s for s in pool if s not in chosen])[:limit]


def _summary(cases):
    matched = sum(case["matched"] for case in cases)
    return dict(total_checks=len(cases), matched_checks=matched,
                parity_rate=matched / len(cases) if cases else 0.0,
                duckdb_total_ms=round(sum(c["duckdb_ms"] for c in cases), 3),
                spark_total_ms=round(sum(c["spark_ms"] for c in cases), 3))


def compare_duckdb_vs_spark_parity(scenarios=None, *, limit=16, spark=None) -> dict:
    selected = _sample(suite.ALL_SCENARIOS if scenarios is None else scenarios, limit)
    cases = []
    with _session(spark) as session:
        for scenario in selected:
            for variant in ("source_sql", "reference_sql"):
                sql = getattr(scenario, variant)
                started = perf_counter()
                duck = suite.verify_candidate_duckdb(scenario, sql)
                duck_ms = _elapsed(started)
                started = perf_counter()
                distributed = verify_candidate_spark(scenario, sql, spark=session)
                spark_ms = _elapsed(started)
                # A Spark runtime failure must never count as a matching rejection.
                fields = ("passed", "initial_passed", "holdout_passed", "source_failures", "valid_sql")
                mismatches = [field for field in fields if duck[field] != distributed[field]]
                cases.append(dict(scenario_id=scenario.id, family=scenario.family, category=scenario.category,
                                  split=scenario.split, variant=variant, matched=not mismatches,
                                  mismatches=mismatches, duckdb_passed=duck["passed"],
                                  spark_passed=distributed["passed"], duckdb_ms=duck_ms, spark_ms=spark_ms,
                                  duckdb=duck, spark={k: distributed[k] for k in duck}))
    return dict(**_summary(cases), cases=cases)


_SCALE_SQL = {
    "payment_preaggregation": """
        with payments as (
            select order_id, sum(amount_cents) as paid_cents from raw_payments group by order_id
        )
        select o.channel, count(*) as orders, sum(o.order_cents) as booked_cents,
               sum(coalesce(p.paid_cents, 0)) as paid_cents
        from raw_orders o left join payments p on o.order_id = p.order_id
        where o.deleted_at is null group by o.channel
    """,
    "scd2_current_tier": """
        select c.tier, count(*) as orders, sum(o.order_cents) as booked_cents
        from raw_orders o join raw_customers_scd c on o.customer_id = c.customer_id
        where c.is_current = true and o.deleted_at is null group by c.tier
    """,
    "weighted_margin": """
        with latest as (
            select order_id, amount_cents, cost_cents from raw_order_items
            qualify row_number() over (
                partition by item_id order by ingested_at desc, ingestion_id desc
            ) = 1
        )
        select o.channel, sum(i.amount_cents) as revenue_cents,
               sum(i.amount_cents - i.cost_cents) as margin_cents,
               sum(i.amount_cents - i.cost_cents) / nullif(sum(i.amount_cents), 0) as margin_rate
        from latest i join raw_orders o on o.order_id = i.order_id
        where o.deleted_at is null group by o.channel
    """,
}


def _parquet_files(directory, work, n_orders):
    directory.mkdir(parents=True, exist_ok=True)
    files = {table: directory / f"{table}.parquet" for table in warehouse_scale.RAW_TABLES}
    if all(path.is_file() for path in files.values()):
        return files
    if any(path.exists() for path in files.values()):
        raise ValueError("Incomplete warehouse Parquet set")
    db_path = work / "warehouse.duckdb"
    warehouse_scale.generate_warehouse_data(db_path, n_orders=n_orders)
    with duckdb.connect(str(db_path), read_only=True) as db:
        for table, path in files.items():
            db.execute(f"COPY {table} TO ? (FORMAT PARQUET)", [str(path)])
    return files


def benchmark_duckdb_vs_spark_scale(n_orders=100_000, *, parquet_dir=None, spark=None) -> dict:
    """Compare fully materialized queries over the very same local Parquet files."""
    if n_orders < 1:
        raise ValueError("n_orders must be positive")
    queries = []
    with _session(spark) as root, tempfile.TemporaryDirectory() as tmp, duckdb.connect() as db:
        session = _isolated_session(root)
        work = Path(tmp)
        directory = Path(parquet_dir).resolve() if parquet_dir is not None else work
        files = _parquet_files(directory, work, n_orders)
        for table, path in files.items():
            db.read_parquet(str(path)).create_view(table)
            session.read.parquet(path.as_uri()).createOrReplaceTempView(table)
        actual_orders = db.execute("select count(*) from raw_orders").fetchone()[0]
        for name, sql in _SCALE_SQL.items():
            rendered = transpile_to_spark_sql(sql, warehouse_scale.RAW_TABLES)
            started = perf_counter()
            result = db.execute(sql)
            columns = [field[0] for field in result.description]
            expected = result.fetchall()
            duck_ms = _elapsed(started)
            started = perf_counter()
            frame = session.sql(rendered)
            actual = [tuple(row) for row in frame.collect()]
            spark_ms = _elapsed(started)
            # Integer cents and a single final division allow exact comparison.
            matched = frame.columns == columns and Counter(expected) == Counter(actual)
            queries.append(dict(name=name, matched=matched, duckdb_ms=duck_ms, spark_ms=spark_ms,
                                columns=columns, duckdb_rows=sorted(expected), spark_rows=sorted(actual)))
    return dict(**_summary(queries), n_orders=actual_orders, queries=queries)


def format_parity_markdown(report):
    if "parity" in report:
        return "\n".join(format_parity_markdown(report[k]) for k in ("parity", "scale"))
    scale = "queries" in report
    title = f"Scale benchmark ({report['n_orders']:,} orders)" if scale else "Validation parity"
    lines = [f"## DuckDB vs PySpark — {title}", "",
             f"Matched **{report['matched_checks']}/{report['total_checks']}** "
             f"({report['parity_rate']:.1%}). DuckDB {report['duckdb_total_ms']:.2f} ms, "
             f"PySpark {report['spark_total_ms']:.2f} ms.", "",
             "| Query | DuckDB ms | PySpark ms | Match |" if scale else
             "| Scenario | Variant | DuckDB ms | PySpark ms | Match |",
             "|---|---:|---:|---|" if scale else "|---|---|---:|---:|---|"]
    for row in report["queries" if scale else "cases"]:
        label = row["name"] if scale else f"{row['scenario_id']} | {row['variant']}"
        status = "Yes" if row["matched"] else "No"
        if row.get("mismatches"):
            status += " (" + ", ".join(row["mismatches"]) + ")"
        lines.append(f"| {label} | {row['duckdb_ms']:.2f} | {row['spark_ms']:.2f} | {status} |")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-parity", action="store_true")
    parser.add_argument("--limit", type=int, default=16)
    parser.add_argument("--benchmark-scale", action="store_true")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--markdown-out", type=Path)
    args = parser.parse_args(argv)
    if not (args.check_parity or args.benchmark_scale):
        parser.error("Choose --check-parity and/or --benchmark-scale")
    if args.limit < 1 or args.rows < 1:
        parser.error("--limit and --rows must be positive")
    if not spark_available()["ready"]:
        parser.error("PySpark and Java are required. Install requirements/spark.txt and Java 17.")
    results = {}
    with _session(None) as spark:
        if args.check_parity:
            results["parity"] = compare_duckdb_vs_spark_parity(limit=args.limit, spark=spark)
        if args.benchmark_scale:
            results["scale"] = benchmark_duckdb_vs_spark_scale(args.rows, spark=spark)
    report = results if len(results) > 1 else next(iter(results.values()))
    body = json.dumps(report, indent=2) + "\n"
    for path, content in ((args.out, body), (args.markdown_out, format_parity_markdown(report))):
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    print(body, end="")
    return int(any(r["parity_rate"] != 1 for r in results.values()))


if __name__ == "__main__":
    raise SystemExit(main())
