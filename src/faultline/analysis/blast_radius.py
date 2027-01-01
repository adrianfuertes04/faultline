"""16-model blast radius and data FinOps impact analyzer for enterprise dbt builds."""
from __future__ import annotations

import argparse
from collections import deque
from decimal import Decimal
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

import duckdb

from faultline.analysis import enterprise_rca
from faultline.analysis import rca
from faultline.evaluation import warehouse_scale
from faultline.paths import REPO_ROOT

BQ_PRICE_USD_PER_TB = 6.25
SQL_FAULTS = (
    "int_payment_fanout",
    "scd2_missing_current",
    "incremental_watermark_drift",
    "mart_margin_unweighted",
)
DEFAULT_REPORT_PATH = REPO_ROOT / "examples" / "blast-radius-report.json"

COST_METHODOLOGY = {
    "scan_bytes_proxy": (
        "Analytical estimate computed as rows_after * estimated_row_width_bytes using "
        "DuckDB column type widths (and average octet_length for VARCHAR/BLOB columns, "
        "defaulting to 16 bytes when empty)."
    ),
    "pricing_model": (
        f"BigQuery on-demand analysis pricing at ${BQ_PRICE_USD_PER_TB:.2f} per TB "
        "(estimated_scan_bytes / 1e12 * 6.25)."
    ),
    "backfill_scope": (
        "Transitive culprit+ DAG slice (culprit_node and all downstream dependents); "
        "also reports changed-only and full-warehouse scan estimates for comparison."
    ),
    "disclaimer": "Analytical estimate based on DuckDB relation size proxy, not billed cloud telemetry.",
}

_SKIP_EXACT_COLS = {"id", "sku", "key", "uuid", "year", "month", "day"}
_SKIP_SUFFIXES = ("_id", "_key", "_uuid", "_sku", "_date", "_at", "_ts", "_timestamp", "_flag")
_SKIP_PREFIXES = ("is_", "has_")
_NUMERIC_TYPE_PREFIXES = (
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "INT",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
    "FLOAT",
    "REAL",
    "DOUBLE",
    "DECIMAL",
    "NUMERIC",
)
_FIXED_TYPE_WIDTHS = {
    "BOOLEAN": 1,
    "BOOL": 1,
    "TINYINT": 1,
    "UTINYINT": 1,
    "INT1": 1,
    "SMALLINT": 2,
    "USMALLINT": 2,
    "INT2": 2,
    "INTEGER": 4,
    "INT": 4,
    "INT4": 4,
    "UINTEGER": 4,
    "FLOAT": 4,
    "FLOAT4": 4,
    "REAL": 4,
    "DATE": 4,
    "BIGINT": 8,
    "INT8": 8,
    "UBIGINT": 8,
    "DOUBLE": 8,
    "FLOAT8": 8,
    "TIMESTAMP": 8,
    "TIMESTAMPTZ": 8,
    "TIMESTAMP_S": 8,
    "TIMESTAMP_MS": 8,
    "TIMESTAMP_NS": 8,
    "TIME": 8,
    "DECIMAL": 8,
    "NUMERIC": 8,
    "HUGEINT": 16,
    "UHUGEINT": 16,
    "UUID": 16,
    "INTERVAL": 16,
}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sql_path(path: str | Path) -> str:
    return Path(path).resolve().as_posix().replace("'", "''")


def _infer_layer(node: dict[str, Any]) -> str:
    if node.get("layer"):
        return str(node["layer"])
    return rca._infer_layer(node["name"], node.get("resource_type", "model"))


def _is_numeric_type(dtype: str) -> bool:
    upper = dtype.upper().strip()
    base = upper.split("(", 1)[0].strip()
    return base in _NUMERIC_TYPE_PREFIXES


def _is_kpi_column(name: str, dtype: str) -> bool:
    if not _is_numeric_type(dtype):
        return False
    low = name.lower()
    if low in _SKIP_EXACT_COLS:
        return False
    if low.endswith(_SKIP_SUFFIXES):
        return False
    if low.startswith(_SKIP_PREFIXES):
        return False
    return True


def _to_number(value: Any) -> int | float:
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return round(float(value), 6)
    num = float(value)
    if not math.isfinite(num):
        return 0.0
    if num.is_integer():
        return int(num)
    return round(num, 6)


def _estimate_cost_usd(scan_bytes: int) -> float:
    return round((scan_bytes / 1e12) * BQ_PRICE_USD_PER_TB, 10)


def _estimate_row_width_bytes(
    conn: duckdb.DuckDBPyConnection,
    table_ident: str,
    columns: list[tuple[str, str]],
    row_count: int,
) -> float:
    if not columns:
        return 0.0
    total = 0.0
    for col_name, dtype in columns:
        upper = dtype.upper().strip()
        base = upper.split("(", 1)[0].strip()
        if base in ("VARCHAR", "TEXT", "CHAR", "STRING", "BLOB", "BYTEA"):
            if row_count == 0:
                total += 16.0
            else:
                quoted = _quote_ident(col_name)
                avg_len = conn.execute(
                    f"SELECT COALESCE(AVG(OCTET_LENGTH(CAST({quoted} AS BLOB))), 16.0) FROM main.{table_ident}"
                ).fetchone()[0]
                total += float(avg_len)
        elif base in _FIXED_TYPE_WIDTHS:
            total += float(_FIXED_TYPE_WIDTHS[base])
        else:
            total += 8.0
    return round(max(total, 1.0), 2)


def _downstream_nodes(dag: dict[str, Any], culprit_node: str | None) -> set[str]:
    if not culprit_node:
        return set()
    children: dict[str, set[str]] = {}
    for node in dag.get("nodes", []):
        name = node["name"]
        children.setdefault(name, set())
        for dep in node.get("depends_on", ()):
            children.setdefault(dep, set()).add(name)
    for edge in dag.get("edges", ()):
        children.setdefault(edge["source"], set()).add(edge["target"])

    downstream: set[str] = set()
    queue = deque(children.get(culprit_node, ()))
    while queue:
        curr = queue.popleft()
        if curr == culprit_node or curr in downstream:
            continue
        downstream.add(curr)
        queue.extend(children.get(curr, ()))
    return downstream


def _materialize_db(
    conn: duckdb.DuckDBPyConnection,
    db_path: str | Path,
    prefix: str,
    model_names: list[str],
) -> dict[str, dict[str, Any]]:
    """Attach one DuckDB file as 'lab' (read_only), materialize models, and detach."""
    escaped = _sql_path(db_path)
    conn.execute(f"ATTACH '{escaped}' AS lab (READ_ONLY)")
    try:
        available = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_catalog = 'lab' AND table_schema = 'main'"
            ).fetchall()
        }
        by_lower = {name.lower(): name for name in available}
        meta: dict[str, dict[str, Any]] = {}
        for name in model_names:
            actual = by_lower.get(name.lower())
            if actual is None:
                raise ValueError(f"Model {name!r} not found in {prefix} database")
            target_ident = _quote_ident(f"{prefix}_{name}")
            src_ident = _quote_ident(actual)
            conn.execute(f"CREATE TABLE main.{target_ident} AS SELECT * FROM lab.main.{src_ident}")
            cols = [
                (str(r[0]), str(r[1]))
                for r in conn.execute(f"DESCRIBE main.{target_ident}").fetchall()
            ]
            meta[name] = {"table": target_ident, "columns": cols}
        return meta
    finally:
        conn.execute("DETACH lab")


def _compute_kpi_deltas(
    conn: duckdb.DuckDBPyConnection,
    broken_ident: str,
    fixed_ident: str,
    common_kpi_cols: list[str],
) -> dict[str, dict[str, int | float | None]]:
    deltas: dict[str, dict[str, int | float | None]] = {}
    if not common_kpi_cols:
        return deltas
    exprs = ", ".join(f"COALESCE(SUM({_quote_ident(col)}), 0)" for col in common_kpi_cols)
    before_vals = conn.execute(f"SELECT {exprs} FROM main.{broken_ident}").fetchone()
    after_vals = conn.execute(f"SELECT {exprs} FROM main.{fixed_ident}").fetchone()
    for col, raw_before, raw_after in zip(common_kpi_cols, before_vals, after_vals):
        sum_before = _to_number(raw_before)
        sum_after = _to_number(raw_after)
        delta_raw = sum_after - sum_before
        delta = delta_raw if isinstance(sum_before, int) and isinstance(sum_after, int) else round(delta_raw, 6)
        if sum_before == 0:
            pct_change: float | None = 0.0 if sum_after == 0 else None
        else:
            pct_change = round(((sum_after - sum_before) / abs(sum_before)) * 100.0, 4)
        deltas[col] = {
            "sum_before": sum_before,
            "sum_after": sum_after,
            "delta": delta,
            "pct_change": pct_change,
        }
    return deltas


def compute_blast_radius(
    broken_db: str | Path,
    fixed_db: str | Path,
    dag: dict[str, Any],
    culprit_node: str | None,
) -> dict[str, Any]:
    """Compare broken vs fixed DuckDB warehouses across all models in topological DAG order.

    Staging models in enterprise_warehouse are DuckDB views referencing catalog "lab".
    Each database is attached one at a time as ``lab (READ_ONLY)``, materialized into
    in-memory tables ``broken_<name>`` / ``fixed_<name>``, and detached before attaching
    the second database. External access is disabled before running diff and KPI queries.
    """
    model_nodes = [
        node for node in dag.get("nodes", [])
        if node.get("resource_type", "model") == "model"
    ]
    model_names = [node["name"] for node in model_nodes]
    downstream = _downstream_nodes(dag, culprit_node)

    with duckdb.connect() as conn:
        broken_meta = _materialize_db(conn, broken_db, "broken", model_names)
        fixed_meta = _materialize_db(conn, fixed_db, "fixed", model_names)
        conn.execute("SET enable_external_access = false")

        models_out: list[dict[str, Any]] = []
        counts = {
            "culprit_repaired": 0,
            "downstream_corrected": 0,
            "unaffected_clean": 0,
            "unexpected_regressions": 0,
        }
        total_rows_changed = 0
        backfill_bytes = 0
        changed_bytes = 0
        full_warehouse_bytes = 0
        selected_backfill_models = 0
        changed_models = 0

        for node in model_nodes:
            name = node["name"]
            b_info = broken_meta[name]
            f_info = fixed_meta[name]
            b_tbl = b_info["table"]
            f_tbl = f_info["table"]
            b_cols = b_info["columns"]
            f_cols = f_info["columns"]

            rows_before = int(conn.execute(f"SELECT COUNT(*) FROM main.{b_tbl}").fetchone()[0])
            rows_after = int(conn.execute(f"SELECT COUNT(*) FROM main.{f_tbl}").fetchone()[0])
            row_delta = rows_after - rows_before

            b_col_names = [c[0] for c in b_cols]
            f_col_names = [c[0] for c in f_cols]
            schema_changed = b_col_names != f_col_names or (
                [c[1].upper() for c in b_cols] != [c[1].upper() for c in f_cols]
            )

            if b_col_names == f_col_names:
                col_list = ", ".join(_quote_ident(c) for c in b_col_names)
                rows_changed = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(*) FROM (
                            (SELECT {col_list} FROM main.{b_tbl}
                             EXCEPT ALL
                             SELECT {col_list} FROM main.{f_tbl})
                            UNION ALL
                            (SELECT {col_list} FROM main.{f_tbl}
                             EXCEPT ALL
                             SELECT {col_list} FROM main.{b_tbl})
                        )
                        """
                    ).fetchone()[0]
                )
            else:
                rows_changed = max(rows_before, rows_after)

            changed = rows_changed > 0 or schema_changed
            is_culprit = name == culprit_node
            is_downstream = name in downstream

            if is_culprit:
                classification = "culprit_repaired"
                counts["culprit_repaired"] += 1
            elif changed and is_downstream:
                classification = "downstream_corrected"
                counts["downstream_corrected"] += 1
            elif changed:
                classification = "unexpected_regression"
                counts["unexpected_regressions"] += 1
            else:
                classification = "unaffected_clean"
                counts["unaffected_clean"] += 1

            f_type_map = {col: dtype for col, dtype in f_cols}
            b_type_map = {col: dtype for col, dtype in b_cols}
            common_kpi_cols = [
                col
                for col in f_col_names
                if col in b_type_map and _is_kpi_column(col, f_type_map[col]) and _is_kpi_column(col, b_type_map[col])
            ]
            kpi_deltas = _compute_kpi_deltas(conn, b_tbl, f_tbl, common_kpi_cols)

            row_width = _estimate_row_width_bytes(conn, f_tbl, f_cols, rows_after)
            est_scan_bytes = int(round(rows_after * row_width)) if rows_after > 0 else 0
            est_bq_cost = _estimate_cost_usd(est_scan_bytes)

            total_rows_changed += rows_changed
            full_warehouse_bytes += est_scan_bytes
            if is_culprit or is_downstream:
                backfill_bytes += est_scan_bytes
                selected_backfill_models += 1
            if changed:
                changed_bytes += est_scan_bytes
                changed_models += 1

            models_out.append({
                "name": name,
                "layer": _infer_layer(node),
                "classification": classification,
                "is_culprit": is_culprit,
                "is_downstream": is_downstream,
                "changed": changed,
                "schema_changed": schema_changed,
                "rows_before": rows_before,
                "rows_after": rows_after,
                "row_delta": row_delta,
                "rows_changed": rows_changed,
                "estimated_row_width_bytes": row_width,
                "estimated_scan_bytes": est_scan_bytes,
                "estimated_bq_cost_usd": est_bq_cost,
                "kpi_deltas": kpi_deltas,
            })

    savings_pct = (
        round((1.0 - backfill_bytes / full_warehouse_bytes) * 100.0, 2)
        if full_warehouse_bytes > 0
        else 0.0
    )

    return {
        "culprit_node": culprit_node,
        "models_count": len(models_out),
        "downstream_in_dag": [m["name"] for m in models_out if m["is_downstream"]],
        "summary": {
            "culprit_repaired": counts["culprit_repaired"],
            "downstream_corrected": counts["downstream_corrected"],
            "unaffected_clean": counts["unaffected_clean"],
            "unexpected_regressions": counts["unexpected_regressions"],
            "total_rows_changed": total_rows_changed,
            "selected_backfill_models": selected_backfill_models,
            "changed_models": changed_models,
            "cost_basis": "analytical_estimate_row_count_x_row_width",
            "bigquery_price_usd_per_tb": BQ_PRICE_USD_PER_TB,
            "estimated_backfill_scan_bytes": backfill_bytes,
            "estimated_backfill_bq_cost_usd": _estimate_cost_usd(backfill_bytes),
            "estimated_changed_scan_bytes": changed_bytes,
            "estimated_changed_bq_cost_usd": _estimate_cost_usd(changed_bytes),
            "estimated_full_warehouse_scan_bytes": full_warehouse_bytes,
            "estimated_full_warehouse_bq_cost_usd": _estimate_cost_usd(full_warehouse_bytes),
            "scan_savings_vs_full_rebuild_pct": savings_pct,
        },
        "cost_methodology": COST_METHODOLOGY,
        "models": models_out,
    }


def _format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000.0 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1000.0
    return f"{num_bytes} B"


def _format_usd(amount: float) -> str:
    if amount == 0:
        return "$0.00"
    if abs(amount) < 0.01:
        return f"${amount:.7f}".rstrip("0").rstrip(".")
    return f"${amount:,.2f}"


def _format_number(val: int | float) -> str:
    if isinstance(val, int):
        return f"{val:+,d}"
    return f"{val:+,.4f}".rstrip("0").rstrip(".")


def _pick_top_kpi_delta(kpi_deltas: dict[str, dict[str, Any]]) -> str:
    changed = [
        (col, stats)
        for col, stats in kpi_deltas.items()
        if stats.get("delta", 0) != 0
    ]
    if not changed:
        return "—"
    changed.sort(
        key=lambda item: (
            abs(item[1]["pct_change"]) if item[1]["pct_change"] is not None else float("inf"),
            abs(item[1]["delta"]),
        ),
        reverse=True,
    )
    col, stats = changed[0]
    pct = stats["pct_change"]
    pct_str = "new" if pct is None else f"{pct:+.2f}%"
    return f"`{col}` {_format_number(stats['delta'])} ({pct_str})"


def format_blast_radius_markdown(report: dict[str, Any]) -> str:
    """Render an executive GitHub PR markdown summary of a blast radius report."""
    summary = report["summary"]
    culprit = report.get("culprit_node") or "none"
    regressions = summary["unexpected_regressions"]
    status = (
        "PASS — 0 unexpected regressions"
        if regressions == 0
        else f"FAIL — {regressions} unexpected regression(s)"
    )

    lines = [
        f"### Blast Radius & Data FinOps Report: `{culprit}`",
        "",
        f"**Isolation Status:** {status}",
        "",
        (
            f"- **Culprit repaired:** {summary['culprit_repaired']} | "
            f"**Downstream corrected:** {summary['downstream_corrected']} | "
            f"**Unaffected clean:** {summary['unaffected_clean']} | "
            f"**Lateral regressions:** {regressions}"
        ),
        (
            f"- **Rows changed (symmetric diff):** {summary['total_rows_changed']:,} | "
            f"**Backfill slice (`--select {culprit}+`):** "
            f"{summary['selected_backfill_models']}/{report['models_count']} models"
        ),
        (
            f"- **Est. backfill scan:** {_format_bytes(summary['estimated_backfill_scan_bytes'])} | "
            f"**Est. BigQuery cost:** {_format_usd(summary['estimated_backfill_bq_cost_usd'])} "
            f"(vs {_format_bytes(summary['estimated_full_warehouse_scan_bytes'])} / "
            f"{_format_usd(summary['estimated_full_warehouse_bq_cost_usd'])} full rebuild, "
            f"{summary['scan_savings_vs_full_rebuild_pct']:.2f}% scan savings)"
        ),
        "",
        "| Model | Layer | Status | Rows (Before -> After) | Rows Changed | Top KPI Delta | Est. Scan | Est. BQ Cost |",
        "| --- | --- | --- | --- | ---: | --- | ---: | ---: |",
    ]

    for model in report["models"]:
        row_delta = model["row_delta"]
        rows_cell = (
            f"{model['rows_before']:,} -> {model['rows_after']:,}"
            if row_delta == 0
            else f"{model['rows_before']:,} -> {model['rows_after']:,} ({row_delta:+,})"
        )
        lines.append(
            f"| `{model['name']}` | {model['layer']} | `{model['classification']}` | "
            f"{rows_cell} | {model['rows_changed']:,} | {_pick_top_kpi_delta(model['kpi_deltas'])} | "
            f"{_format_bytes(model['estimated_scan_bytes'])} | {_format_usd(model['estimated_bq_cost_usd'])} |"
        )

    lines.extend([
        "",
        (
            f"*Note: Scan bytes and BigQuery on-demand costs (${summary['bigquery_price_usd_per_tb']:.2f}/TB) "
            "are analytical estimates using `rows_after * estimated_row_width_bytes`.*"
        ),
    ])
    return "\n".join(lines)


def _materialize_skipped_models(project_dir: Path) -> None:
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    result = subprocess.run(
        ["dbt", "run", "--profiles-dir", ".", "--no-use-colors", "--quiet"],
        cwd=str(project_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"dbt run failed while materializing skipped models (exit {result.returncode}): "
            f"{result.stdout}\n{result.stderr}"
        )


def evaluate_enterprise_blast_radius(orders: int = 5000) -> dict[str, Any]:
    """Run real dbt builds for baseline and all 4 enterprise SQL faults and measure blast radius."""
    if orders < 1:
        raise ValueError("orders must be positive")
    if not shutil.which("dbt"):
        raise RuntimeError("dbt CLI required on PATH")

    cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="blast_radius_") as tmp:
        tmp_root = Path(tmp)
        baseline_dir = shutil.copytree(
            warehouse_scale.PROJECT,
            tmp_root / "baseline",
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
        )
        baseline_counts = warehouse_scale.generate_warehouse_data(baseline_dir / "lab.duckdb", orders)
        baseline_build = rca.run_dbt_build(baseline_dir)
        baseline_dag = enterprise_rca._read_dag(baseline_dir, baseline_build.returncode)
        if baseline_build.returncode != 0:
            raise RuntimeError("Healthy baseline dbt build failed")
        baseline_models = {
            node["name"] for node in baseline_dag["nodes"] if node["resource_type"] == "model"
        }
        fixed_db = baseline_dir / "lab.duckdb"

        for fault in SQL_FAULTS:
            start = time.perf_counter()
            fault_dir = shutil.copytree(
                warehouse_scale.PROJECT,
                tmp_root / fault,
                ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
            )
            counts = warehouse_scale.generate_warehouse_data(fault_dir / "lab.duckdb", orders)
            if counts != baseline_counts:
                raise RuntimeError(f"Inconsistent benchmark inputs for {fault}")
            warehouse_scale.inject_fault(fault_dir, fault)
            fault_build = rca.run_dbt_build(fault_dir)
            fault_dag = enterprise_rca._read_dag(fault_dir, fault_build.returncode)
            fault_models = {
                node["name"] for node in fault_dag["nodes"] if node["resource_type"] == "model"
            }
            if fault_models != baseline_models:
                raise RuntimeError(f"Model set mismatch for {fault}")

            failing_tests = sorted(
                name
                for name, test in fault_dag["tests"].items()
                if test["status"] in {"fail", "warn"}
            )
            skipped_models = sorted(
                node["name"]
                for node in fault_dag["nodes"]
                if node["resource_type"] == "model" and node["exec_status"] == "skipped"
            )
            if skipped_models:
                # dbt build halts downstream execution when an upstream test fails;
                # run dbt run so downstream models are materialized for full blast-radius measurement.
                _materialize_skipped_models(fault_dir)

            culprit_node, _action = enterprise_rca.EXPECTED[fault]
            report = compute_blast_radius(
                broken_db=fault_dir / "lab.duckdb",
                fixed_db=fixed_db,
                dag=baseline_dag,
                culprit_node=culprit_node,
            )
            elapsed_ms = round((time.perf_counter() - start) * 1000)
            cases.append({
                "fault": fault,
                "culprit_node": culprit_node,
                "failing_tests": failing_tests,
                "dbt_build_skipped_models": skipped_models,
                "elapsed_ms": elapsed_ms,
                "report": report,
            })

    total_regressions = sum(case["report"]["summary"]["unexpected_regressions"] for case in cases)
    return {
        "schema_version": "1.0",
        "orders": baseline_counts["raw_orders"],
        "raw_rows": sum(baseline_counts.values()),
        "models_count": len(baseline_models),
        "total_faults": len(cases),
        "total_unexpected_regressions": total_regressions,
        "all_clean_isolation": total_regressions == 0,
        "cost_methodology": COST_METHODOLOGY,
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=5000, help="Number of synthetic orders")
    parser.add_argument("--out", type=Path, help="Output path for report JSON")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Read the recorded report JSON instead of running live dbt builds",
    )
    args = parser.parse_args(argv)

    if args.orders < 1:
        parser.error("--orders must be positive")

    if args.offline:
        payload = json.loads(DEFAULT_REPORT_PATH.read_text(encoding="utf-8"))
    else:
        if not shutil.which("dbt"):
            parser.error("dbt CLI required on PATH (or pass --offline)")
        payload = evaluate_enterprise_blast_radius(orders=args.orders)

    output = json.dumps(payload, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output, encoding="utf-8", newline="\n")
    else:
        print(output, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
