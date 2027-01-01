"""Generate and exercise the enterprise DuckDB warehouse in an isolated dbt project."""
from __future__ import annotations

import argparse
import json
import operator
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import duckdb

from faultline.paths import REPO_ROOT


PROJECT = REPO_ROOT / "enterprise_warehouse"
RAW_TABLES = ("raw_orders", "raw_order_items", "raw_payments", "raw_customers_scd", "raw_shipments")


def generate_warehouse_data(db_path, n_orders=100_000, holdout=False, seed=42):
    """Replace the five raw tables atomically. Return physical row counts by table.

    The order header is the control total. Integer remainders go to the first
    line or installment so splitting an order never introduces rounding drift.
    """
    n_orders, seed = operator.index(n_orders), operator.index(seed)
    if n_orders < 1:
        raise ValueError("n_orders must be positive")
    month, days = ("2025-02-01", 28) if holdout else ("2025-01-01", 31)
    customers = max(1, n_orders // 4)
    copies = 3 if holdout else 2
    with duckdb.connect(str(db_path)) as db:
        db.execute("begin transaction")
        db.execute(f"""
            create temp table orders_batch as
            select
                i as order_id,
                1 + (hash(i, {seed}, 1) % {customers})::bigint as customer_id,
                date '{month}' + (hash(i, {seed}, 2) % {days})::int as order_date,
                case when {holdout} and i % 17 = 0 then 'invoice'
                     when i % 10 < 5 then 'web'
                     when i % 10 < 8 then 'mobile'
                     else 'partner' end as channel,
                case when {holdout} and i % 997 = 1 then 50000000
                     else 500 + (hash(i, {seed}, 3) % 50000)::bigint end as order_cents,
                case when i % 53 = 0 then order_date + interval '2 days' end as deleted_at,
                1 + (hash(i, {seed}, 4) % 4)::int as line_count,
                case when i % 7 = 0 then 3 when i % 4 = 0 then 2 else 1 end as installments
            from range(1, {n_orders + 1}) as ids(i);

            create or replace table raw_orders as
            select * exclude (line_count, installments) from orders_batch;

            create or replace table raw_order_items as
            with lines as (
                select order_id * 10 + line_no as item_id, order_id, order_date as event_date,
                       1 + (hash(order_id, line_no, {seed}) % 5000)::int as sku,
                       order_cents // line_count
                           + if(line_no = 1, order_cents % line_count, 0) as amount_cents
                from orders_batch
                cross join range(1, 5) as line_numbers(line_no)
                where line_no <= line_count
            )
            select item_id * 10 + batch_id as ingestion_id, item_id, order_id, event_date, sku,
                   amount_cents, amount_cents * (35 + sku % 56) // 100 as cost_cents,
                   batch_id, event_date + (batch_id - 1) * interval '5 days'
                       + (hash(item_id, {seed}) % 24)::int * interval '1 hour' as ingested_at
            from lines
            cross join range(1, {copies + 1}) as batches(batch_id)
            where batch_id = 1 or order_id % 23 = 0;

            create or replace table raw_payments as
            select order_id * 10 + part as payment_id, order_id,
                   order_date + (hash(order_id, {seed}, 5) % 6)::int
                       + if(part = 0, 10, (part - 1)::int * 2) as settled_date,
                   if(part = 0, 'refund', 'capture') as payment_type,
                   case when part = 0 then -(order_cents // 3)
                        else order_cents // installments
                             + if(part = 1, order_cents % installments, 0) end as amount_cents
            from orders_batch
            cross join range(0, 4) as parts(part)
            where channel <> 'invoice' and order_id % 29 <> 0
              and (part between 1 and installments or (part = 0 and order_id % 13 = 0));

            create or replace table raw_customers_scd as
            with customers as (
                select customer_id, case when {holdout} and customer_id % 11 = 1 then 4
                                         when customer_id % 5 = 0 then 2 else 1 end as versions
                from range(1, {customers + 1}) as ids(customer_id)
            )
            select customer_id * 10 + v as version_id, customer_id,
                   ['standard', 'silver', 'gold', 'platinum'][v] as tier,
                   date '{month}' - ((versions - v) * 90)::int as valid_from,
                   case when v < versions then valid_from + 90 end as valid_to,
                   v = versions as is_current
            from customers cross join range(1, 5) as history(v)
            where v <= versions;

            create or replace table raw_shipments as
            select order_id as shipment_id, order_id,
                   order_date + (hash(order_id, {seed}, 6) % 5)::int as shipped_date,
                   order_date + 5 as promised_date,
                   case when order_id % 31 <> 0 then
                       shipped_date + 1 + (hash(order_id, {seed}, 7) % 5)::int end as delivered_date
            from orders_batch
            where order_id % 19 <> 0;
        """)
        counts = {name: db.execute(f"select count(*) from {name}").fetchone()[0] for name in RAW_TABLES}
        db.execute("commit")
    return counts


# Each mutation preserves valid SQL. Data tests, rather than parser errors, should catch it.
_SQL_FAULTS = {
    "int_payment_fanout": (
        "intermediate/int_order_payments.sql",
        "from {{ ref('stg_payments') }} p",
        "from {{ ref('stg_payments') }} p\njoin {{ ref('stg_order_items') }} i using (order_id)",
    ),
    "scd2_missing_current": (
        "intermediate/int_customer_current.sql", "where is_current = true", "",
    ),
    "incremental_watermark_drift": (
        "intermediate/int_daily_incremental_events.sql",
        "order_id, event_date, amount_cents",
        "order_id, cast(ingested_at as date) as event_date, amount_cents",
    ),
    "mart_margin_unweighted": (
        "marts/mart_margin_analytics.sql",
        "{{ safe_divide('sum(margin_cents)', 'sum(amount_cents)') }}",
        "avg({{ safe_divide('margin_cents', 'amount_cents') }})",
    ),
}
FAULTS = (*_SQL_FAULTS, "upstream_pk_corruption")


def inject_fault(project_dir, fault_name):
    """Apply one named fault to a working copy containing lab.duckdb."""
    project = Path(project_dir).resolve()
    if project == PROJECT:
        raise ValueError("Inject faults in a copy of enterprise_warehouse")
    if fault_name == "upstream_pk_corruption":
        path = project / "lab.duckdb"
        if not path.is_file():
            raise FileNotFoundError(path)
        with duckdb.connect(str(path)) as db:
            db.execute("insert into raw_orders select * from raw_orders order by order_id limit 1")
        return
    if fault_name not in _SQL_FAULTS:
        raise ValueError(f"Unknown fault: {fault_name}")
    relative, before, after = _SQL_FAULTS[fault_name]
    model = project / "models" / relative
    sql = model.read_text(encoding="utf-8")
    if sql.count(before) != 1:
        raise ValueError(f"Expected one mutation site for {fault_name} in {model}")
    model.write_text(sql.replace(before, after), encoding="utf-8")


def _run_project(project, args):
    shutil.copytree(PROJECT, project, dirs_exist_ok=True)
    start = time.perf_counter()
    counts = generate_warehouse_data(project / "lab.duckdb", args.rows, args.holdout, args.seed)
    print(f"Generated {sum(counts.values()):,} rows in {time.perf_counter() - start:.3f}s: {counts}",
          flush=True)
    if args.inject:
        inject_fault(project, args.inject)
        print(f"Injected {args.inject}", flush=True)
    if args.verify_healthy or args.inject:
        result = subprocess.run(
            ["dbt", "build", "--profiles-dir", ".", "--quiet"], cwd=project,
            env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        )
        artifact = project / "target" / "run_results.json"
        if artifact.is_file():
            results = json.loads(artifact.read_text(encoding="utf-8"))["results"]
            passed = sum(r["status"] in ("success", "pass") for r in results)
            print(f"dbt build: {passed}/{len(results)} passed")
        return result.returncode
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100_000, help="Number of orders")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--holdout", action="store_true")
    parser.add_argument("--project-dir", type=Path, help="Keep the generated project in a new or empty directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-healthy", action="store_true", help="Run dbt build on the clean dataset")
    mode.add_argument("--inject", choices=FAULTS, help="Run a faulty build and return dbt's exit status")
    args = parser.parse_args()
    if args.rows < 1:
        parser.error("--rows must be positive")
    if (args.verify_healthy or args.inject) and not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")
    if args.project_dir:
        project = args.project_dir.resolve()
        if project == PROJECT or PROJECT in project.parents:
            parser.error("--project-dir must be outside the template")
        if project.exists() and (not project.is_dir() or any(project.iterdir())):
            parser.error("--project-dir must be new or empty")
        return _run_project(project, args)
    with tempfile.TemporaryDirectory() as tmp:
        return _run_project(Path(tmp), args)


if __name__ == "__main__":
    raise SystemExit(main())
