"""Automatic multi-layer dbt DAG root cause analysis and localization benchmark."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage as sqlglot_lineage

FAULT_MODES = (
    "int_fanout",
    "mart_refund_filter",
    "stg_soft_delete",
    "raw_source_duplicate",
    "healthy",
)

_DBT_PROJECT_YML = """name: faultline_rca
version: '1.0.0'
profile: faultline_rca
models:
  faultline_rca:
    +materialized: table
"""

_PROFILES_YML = """faultline_rca:
  target: lab
  outputs:
    lab:
      type: duckdb
      path: lab.duckdb
      threads: 2
"""

_RAW_ORDERS_CLEAN = """order_id,order_date,channel,order_cents,deleted_at
1,2025-01-01,web,10000,
2,2025-01-01,store,8000,
3,2025-01-02,web,12000,
4,2025-01-02,mobile,5000,
5,2025-01-03,app,9000,
6,2025-01-03,web,7000,2025-01-04
7,2025-01-04,store,6000,
8,2025-01-04,app,4000,2025-01-05
"""

_RAW_ORDERS_DUPLICATE = """order_id,order_date,channel,order_cents,deleted_at
1,2025-01-01,web,10000,
1,2025-01-01,web,10000,
2,2025-01-01,store,8000,
3,2025-01-02,web,12000,
4,2025-01-02,mobile,5000,
5,2025-01-03,app,9000,
6,2025-01-03,web,7000,2025-01-04
7,2025-01-04,store,6000,
8,2025-01-04,app,4000,2025-01-05
"""

_RAW_PAYMENTS_CSV = """payment_id,order_id,payment_date,amount_cents
101,1,2025-01-01,6000
102,1,2025-01-01,4000
103,2,2025-01-01,8000
104,2,2025-01-01,-2000
105,3,2025-01-02,12000
106,5,2025-01-03,-3000
107,7,2025-01-04,3000
108,7,2025-01-04,3000
"""

_SEEDS_SCHEMA_YML = """version: 2
seeds:
  - name: raw_orders
    columns:
      - name: order_id
        data_tests: [unique, not_null]
      - name: order_date
        data_tests: [not_null]
      - name: order_cents
        data_tests: [not_null]
  - name: raw_payments
    columns:
      - name: payment_id
        data_tests: [unique, not_null]
      - name: order_id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('raw_orders')
                field: order_id
"""

_MODELS_SCHEMA_YML = """version: 2
models:
  - name: stg_orders
    columns:
      - name: order_id
        data_tests:
          - unique:
              config:
                severity: warn
          - not_null:
              config:
                severity: warn
  - name: stg_payments
    columns:
      - name: payment_id
        data_tests:
          - unique:
              config:
                severity: warn
          - not_null:
              config:
                severity: warn
  - name: int_order_payments
    columns:
      - name: order_id
        data_tests:
          - unique:
              config:
                severity: warn
          - not_null:
              config:
                severity: warn
  - name: mart_daily_revenue
    columns:
      - name: order_date
        data_tests: [unique, not_null]
"""

_STG_ORDERS_HEALTHY = """select
    order_id,
    order_date,
    channel,
    order_cents,
    deleted_at
from {{ ref('raw_orders') }}
where deleted_at is null
"""

_STG_ORDERS_SOFT_DELETE_BUG = """select
    order_id,
    order_date,
    channel,
    order_cents,
    deleted_at
from {{ ref('raw_orders') }}
"""

_STG_PAYMENTS_SQL = """select
    payment_id,
    order_id,
    payment_date,
    amount_cents
from {{ ref('raw_payments') }}
"""

_INT_ORDER_PAYMENTS_HEALTHY = """with payments_by_order as (
    select
        order_id,
        sum(amount_cents) as paid_cents,
        count(*) as payment_events
    from {{ ref('stg_payments') }}
    group by order_id
)
select
    o.order_id,
    o.order_date,
    o.channel,
    o.order_cents as booked_cents,
    coalesce(p.paid_cents, 0) as paid_cents,
    coalesce(p.payment_events, 0) as payment_events
from {{ ref('stg_orders') }} o
left join payments_by_order p on o.order_id = p.order_id
"""

_INT_ORDER_PAYMENTS_FANOUT_BUG = """select
    o.order_id,
    o.order_date,
    o.channel,
    o.order_cents as booked_cents,
    coalesce(p.amount_cents, 0) as paid_cents,
    case when p.payment_id is not null then 1 else 0 end as payment_events
from {{ ref('stg_orders') }} o
left join {{ ref('stg_payments') }} p on o.order_id = p.order_id
"""

_MART_DAILY_REVENUE_HEALTHY = """select
    order_date,
    count(distinct order_id) as order_count,
    sum(booked_cents) as booked_cents,
    sum(paid_cents) as paid_cents
from {{ ref('int_order_payments') }}
group by order_date
"""

_MART_DAILY_REVENUE_REFUND_BUG = """select
    order_date,
    count(distinct order_id) as order_count,
    sum(booked_cents) as booked_cents,
    sum(paid_cents) as paid_cents
from {{ ref('int_order_payments') }}
where paid_cents > 0
group by order_date
"""

_TESTS = {
    "stg_orders_no_soft_deletes.sql": """{{ config(severity='warn') }}
select order_id, deleted_at
from {{ ref('stg_orders') }}
where deleted_at is not null
""",
    "int_bookings_reconcile.sql": """{{ config(severity='warn') }}
with expected as (
    select sum(order_cents) as expected_booked
    from {{ ref('stg_orders') }}
),
actual as (
    select sum(booked_cents) as actual_booked
    from {{ ref('int_order_payments') }}
)
select e.expected_booked, a.actual_booked
from expected e
cross join actual a
where e.expected_booked is distinct from a.actual_booked
""",
    "mart_bookings_reconcile.sql": """with expected as (
    select order_date, sum(order_cents) as expected_booked
    from {{ ref('raw_orders') }}
    where deleted_at is null
    group by order_date
)
select e.order_date, e.expected_booked, a.booked_cents as actual_booked
from expected e
full outer join {{ ref('mart_daily_revenue') }} a using (order_date)
where e.expected_booked is distinct from a.booked_cents
""",
    "mart_paid_reconcile.sql": """with active_orders as (
    select order_id, order_date
    from {{ ref('raw_orders') }}
    where deleted_at is null
),
expected as (
    select o.order_date, sum(coalesce(p.amount_cents, 0)) as expected_paid
    from active_orders o
    left join {{ ref('raw_payments') }} p on o.order_id = p.order_id
    group by o.order_date
)
select e.order_date, e.expected_paid, a.paid_cents as actual_paid
from expected e
full outer join {{ ref('mart_daily_revenue') }} a using (order_date)
where e.expected_paid is distinct from a.paid_cents
""",
}

_REF_RE = re.compile(r"\{\{\s*ref\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\)\s*\}\}")


def build_multilayer_dag_project(project_dir: str | Path, fault: str = "int_fanout") -> Path:
    """Create a multi-layer dbt DAG project with an optional injectable fault mode."""
    if fault not in FAULT_MODES:
        raise ValueError(f"Unsupported fault mode {fault!r}; expected one of {FAULT_MODES}")

    root = Path(project_dir)
    (root / "seeds").mkdir(parents=True, exist_ok=True)
    (root / "models").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)

    (root / "dbt_project.yml").write_text(_DBT_PROJECT_YML, encoding="utf-8", newline="\n")
    (root / "profiles.yml").write_text(_PROFILES_YML, encoding="utf-8", newline="\n")
    (root / "seeds/schema.yml").write_text(_SEEDS_SCHEMA_YML, encoding="utf-8", newline="\n")
    (root / "models/schema.yml").write_text(_MODELS_SCHEMA_YML, encoding="utf-8", newline="\n")

    raw_orders_csv = _RAW_ORDERS_DUPLICATE if fault == "raw_source_duplicate" else _RAW_ORDERS_CLEAN
    (root / "seeds/raw_orders.csv").write_text(raw_orders_csv, encoding="utf-8", newline="\n")
    (root / "seeds/raw_payments.csv").write_text(_RAW_PAYMENTS_CSV, encoding="utf-8", newline="\n")

    stg_orders_sql = _STG_ORDERS_SOFT_DELETE_BUG if fault == "stg_soft_delete" else _STG_ORDERS_HEALTHY
    int_sql = _INT_ORDER_PAYMENTS_FANOUT_BUG if fault == "int_fanout" else _INT_ORDER_PAYMENTS_HEALTHY
    mart_sql = _MART_DAILY_REVENUE_REFUND_BUG if fault == "mart_refund_filter" else _MART_DAILY_REVENUE_HEALTHY

    (root / "models/stg_orders.sql").write_text(stg_orders_sql, encoding="utf-8", newline="\n")
    (root / "models/stg_payments.sql").write_text(_STG_PAYMENTS_SQL, encoding="utf-8", newline="\n")
    (root / "models/int_order_payments.sql").write_text(int_sql, encoding="utf-8", newline="\n")
    (root / "models/mart_daily_revenue.sql").write_text(mart_sql, encoding="utf-8", newline="\n")

    for filename, content in _TESTS.items():
        (root / "tests" / filename).write_text(content, encoding="utf-8", newline="\n")

    return root


def run_dbt_build(project_dir: str | Path, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    """Execute `dbt build` inside project_dir with telemetry disabled."""
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    result = subprocess.run(
        ["dbt", "build", "--profiles-dir", ".", "--no-use-colors", "--quiet"],
        cwd=str(project_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"dbt build crashed (exit {result.returncode}): {result.stdout}\n{result.stderr}")
    return result


def _infer_layer(name: str, resource_type: str) -> str:
    if resource_type == "seed" or name.startswith("raw_"):
        return "raw"
    if name.startswith("stg_"):
        return "staging"
    if name.startswith("int_"):
        return "intermediate"
    if name.startswith("mart_"):
        return "mart"
    return "model"


def _topological_order(node_names: list[str], edges: list[dict[str, str]]) -> list[str]:
    indegree = {n: 0 for n in node_names}
    adj: dict[str, list[str]] = {n: [] for n in node_names}
    for edge in edges:
        src, dst = edge["source"], edge["target"]
        if src in indegree and dst in indegree:
            adj[src].append(dst)
            indegree[dst] += 1
    queue = deque(sorted(n for n, deg in indegree.items() if deg == 0))
    order: list[str] = []
    while queue:
        curr = queue.popleft()
        order.append(curr)
        for nxt in sorted(adj[curr]):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    for n in sorted(node_names):
        if n not in order:
            order.append(n)
    return order


def _ancestors_map(node_names: list[str], edges: list[dict[str, str]]) -> dict[str, set[str]]:
    parents: dict[str, set[str]] = {n: set() for n in node_names}
    for edge in edges:
        if edge["source"] in parents and edge["target"] in parents:
            parents[edge["target"]].add(edge["source"])
    ancestors: dict[str, set[str]] = {}
    for n in node_names:
        seen: set[str] = set()
        stack = list(parents[n])
        while stack:
            p = stack.pop()
            if p not in seen:
                seen.add(p)
                stack.extend(parents.get(p, ()))
        ancestors[n] = seen
    return ancestors


def _descendants_map(node_names: list[str], edges: list[dict[str, str]]) -> dict[str, set[str]]:
    children: dict[str, set[str]] = {n: set() for n in node_names}
    for edge in edges:
        if edge["source"] in children and edge["target"] in children:
            children[edge["source"]].add(edge["target"])
    descendants: dict[str, set[str]] = {}
    for n in node_names:
        seen: set[str] = set()
        stack = list(children[n])
        while stack:
            c = stack.pop()
            if c not in seen:
                seen.add(c)
                stack.extend(children.get(c, ()))
        descendants[n] = seen
    return descendants


def parse_dbt_dag(project_dir: str | Path) -> dict[str, Any]:
    """Parse target/manifest.json and target/run_results.json into {nodes, edges, tests}."""
    root = Path(project_dir)
    target = root / "target"
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    run_results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))

    manifest_nodes = manifest.get("nodes", {})
    results_by_id = {r["unique_id"]: r for r in run_results.get("results", [])}

    data_nodes_by_uid: dict[str, dict[str, Any]] = {}
    uid_to_name: dict[str, str] = {}
    for uid, meta in manifest_nodes.items():
        rtype = meta.get("resource_type")
        if rtype in {"seed", "model"}:
            name = meta["name"]
            uid_to_name[uid] = name
            data_nodes_by_uid[uid] = meta

    edges: list[dict[str, str]] = []
    edge_set: set[tuple[str, str]] = set()
    for uid, meta in data_nodes_by_uid.items():
        target_name = meta["name"]
        for dep_uid in meta.get("depends_on", {}).get("nodes", []):
            if dep_uid in uid_to_name:
                pair = (uid_to_name[dep_uid], target_name)
                if pair not in edge_set:
                    edge_set.add(pair)
                    edges.append({"source": pair[0], "target": pair[1]})

    node_names = list(uid_to_name.values())
    topo = _topological_order(node_names, edges)
    ancestors = _ancestors_map(node_names, edges)

    tests_out: dict[str, dict[str, Any]] = {}
    node_failed_tests: dict[str, list[str]] = {n: [] for n in node_names}
    node_warned_tests: dict[str, list[str]] = {n: [] for n in node_names}
    node_passed_tests: dict[str, list[str]] = {n: [] for n in node_names}

    for uid, meta in manifest_nodes.items():
        if meta.get("resource_type") != "test":
            continue
        res = results_by_id.get(uid, {})
        t_name = meta["name"]
        t_status = res.get("status", "unknown")
        failures = int(res.get("failures") or 0)
        dep_names = [uid_to_name[d] for d in meta.get("depends_on", {}).get("nodes", []) if d in uid_to_name]

        attached_uid = meta.get("attached_node")
        if attached_uid and attached_uid in uid_to_name:
            subjects = [uid_to_name[attached_uid]]
        else:
            # For singular tests referencing multiple tables, attribute to the most downstream
            # node(s) in the test's dependency subgraph rather than upstream reference seeds.
            subjects = [
                n for n in dep_names
                if not any(n in ancestors.get(other, set()) for other in dep_names if other != n)
            ] or dep_names

        tests_out[t_name] = {
            "unique_id": uid,
            "name": t_name,
            "status": t_status,
            "failures": failures,
            "depends_on": sorted(dep_names),
            "subject_nodes": sorted(subjects),
        }

        for subj in subjects:
            if t_status == "fail" or (t_status == "error"):
                node_failed_tests[subj].append(t_name)
            elif t_status == "warn" and failures > 0:
                node_warned_tests[subj].append(t_name)
            elif t_status == "pass":
                node_passed_tests[subj].append(t_name)

    nodes_out: list[dict[str, Any]] = []
    name_to_uid = {v: k for k, v in uid_to_name.items()}
    for name in topo:
        uid = name_to_uid[name]
        meta = data_nodes_by_uid[uid]
        rtype = meta["resource_type"]
        res = results_by_id.get(uid, {})
        exec_status = res.get("status", "unknown")
        failed = sorted(node_failed_tests[name])
        warned = sorted(node_warned_tests[name])
        passed = sorted(node_passed_tests[name])

        if exec_status == "skipped":
            status = "skipped"
        elif rtype == "seed" and (failed or warned or exec_status == "error"):
            status = "source_corrupted"
        elif failed or warned or exec_status == "error":
            status = "failed"
        else:
            status = "healthy"

        deps = sorted(
            uid_to_name[d]
            for d in meta.get("depends_on", {}).get("nodes", [])
            if d in uid_to_name
        )
        nodes_out.append({
            "id": name,
            "unique_id": uid,
            "name": name,
            "resource_type": rtype,
            "layer": _infer_layer(name, rtype),
            "path": meta.get("original_file_path", "").replace("\\", "/"),
            "status": status,
            "exec_status": exec_status,
            "depends_on": deps,
            "failed_tests": failed,
            "warned_tests": warned,
            "passed_tests": passed,
        })

    return {
        "nodes": nodes_out,
        "edges": sorted(edges, key=lambda e: (e["source"], e["target"])),
        "tests": tests_out,
    }


def _normalize_model_sql(meta: dict[str, Any], project_dir: Path) -> str:
    """Return clean DuckDB SQL with unqualified table names for SQLGlot parsing/lineage."""
    raw = meta.get("raw_code") or meta.get("raw_sql") or ""
    compiled = meta.get("compiled_code") or meta.get("compiled_sql") or ""
    if not compiled and meta.get("compiled_path"):
        cpath = project_dir / meta["compiled_path"]
        if cpath.is_file():
            compiled = cpath.read_text(encoding="utf-8")

    sql = compiled.strip() if compiled.strip() else _REF_RE.sub(r"\1", raw).strip()
    if not sql:
        return ""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
        for tbl in tree.find_all(exp.Table):
            tbl.set("db", None)
            tbl.set("catalog", None)
        return tree.sql(dialect="duckdb")
    except sqlglot.errors.SqlglotError:
        return _REF_RE.sub(r"\1", raw).strip()


def trace_column_lineage(
    project_dir: str | Path,
    model_name: str,
    column_name: str,
) -> list[dict[str, str]]:
    """Trace ordered upstream (model, column) dependencies feeding column_name using SQLGlot."""
    root = Path(project_dir)
    manifest = json.loads((root / "target" / "manifest.json").read_text(encoding="utf-8"))
    manifest_nodes = manifest.get("nodes", {})

    model_sqls: dict[str, str] = {}
    resource_types: dict[str, str] = {}
    for meta in manifest_nodes.values():
        rtype = meta.get("resource_type")
        if rtype in {"model", "seed"}:
            name = meta["name"]
            resource_types[name] = rtype
            if rtype == "model":
                model_sqls[name] = _normalize_model_sql(meta, root)

    if model_name not in model_sqls:
        raise ValueError(f"Model {model_name!r} not found in manifest")

    sources = {k: v for k, v in model_sqls.items() if k != model_name and v}
    lineage_root = sqlglot_lineage(
        column_name,
        model_sqls[model_name],
        sources=sources,
        dialect="duckdb",
    )

    chain: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _record(mod: str, col: str) -> None:
        key = (mod, col)
        if mod and col and key not in seen:
            seen.add(key)
            chain.append({"model": mod, "column": col})

    _record(model_name, column_name)
    known_relations = set(resource_types.keys())

    for node in lineage_root.walk():
        col_part = node.name.split(".")[-1].strip('"')
        src_name = (node.source_name or "").strip('"')
        if src_name in known_relations:
            _record(src_name, col_part)
        elif isinstance(node.source, exp.Table):
            tbl_name = node.source.name
            if tbl_name in known_relations:
                _record(tbl_name, col_part)

    return chain


def probe_layer_invariants(project_dir: str | Path, dag: dict[str, Any]) -> dict[str, Any]:
    """Probe every materialized layer in lab.duckdb topologically to find earliest divergence."""
    root = Path(project_dir)
    db_path = root / "lab.duckdb"
    if not db_path.is_file():
        return {"layers": {}, "earliest_divergence": None, "divergences": [], "baseline": {}}

    layers: dict[str, dict[str, Any]] = {}
    divergences: list[dict[str, Any]] = []

    with duckdb.connect(str(db_path), read_only=True) as conn:
        conn.execute("SET enable_external_access = false")
        existing_tables = {
            row[0].lower()
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        }

        for node in dag["nodes"]:
            name = node["name"]
            if name.lower() not in existing_tables:
                layers[name] = {
                    "materialized": False,
                    "layer": node["layer"],
                    "resource_type": node["resource_type"],
                    "violations": [],
                }
                continue

            row_count = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            cols = [r[0] for r in conn.execute(f'DESCRIBE "{name}"').fetchall()]
            col_set = set(cols)

            distinct_counts: dict[str, int] = {}
            null_rates: dict[str, float] = {}
            for col in cols:
                if col.endswith("_id") or col.endswith("_date") or col in {"channel", "tier"}:
                    distinct_counts[col] = int(
                        conn.execute(f'SELECT COUNT(DISTINCT "{col}") FROM "{name}"').fetchone()[0]
                    )
                non_null = int(conn.execute(f'SELECT COUNT("{col}") FROM "{name}"').fetchone()[0])
                null_rates[col] = round((row_count - non_null) / row_count, 4) if row_count else 0.0

            fanout_ratio = 1.0
            grain_key = None
            if "payment_id" in col_set and name.endswith("payments") and "order_cents" not in col_set and "booked_cents" not in col_set:
                grain_key = "payment_id"
            elif "order_id" in col_set:
                grain_key = "order_id"
            elif "order_date" in col_set:
                grain_key = "order_date"

            if grain_key and distinct_counts.get(grain_key, 0) > 0:
                fanout_ratio = round(row_count / distinct_counts[grain_key], 4)

            totals: dict[str, float] = {}
            for metric_col in ("order_cents", "booked_cents", "amount_cents", "paid_cents"):
                if metric_col in col_set:
                    val = conn.execute(f'SELECT COALESCE(SUM("{metric_col}"), 0) FROM "{name}"').fetchone()[0]
                    totals[metric_col] = float(val)

            soft_deleted_rows = 0
            if "deleted_at" in col_set:
                soft_deleted_rows = int(
                    conn.execute(f'SELECT COUNT(*) FROM "{name}" WHERE "deleted_at" IS NOT NULL').fetchone()[0]
                )

            layers[name] = {
                "materialized": True,
                "layer": node["layer"],
                "resource_type": node["resource_type"],
                "row_count": row_count,
                "columns": cols,
                "grain_key": grain_key,
                "distinct_counts": distinct_counts,
                "null_rates": null_rates,
                "fanout_ratio": fanout_ratio,
                "totals": totals,
                "soft_deleted_rows": soft_deleted_rows,
                "violations": [],
            }

        # Compute authoritative raw source baselines when raw tables exist.
        baseline: dict[str, Any] = {}
        if "raw_orders" in existing_tables:
            raw_o_cols = set(layers["raw_orders"]["columns"])
            if "deleted_at" in raw_o_cols:
                active_cnt, active_booked = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(order_cents), 0) FROM raw_orders WHERE deleted_at IS NULL"
                ).fetchone()
                total_deleted = int(
                    conn.execute("SELECT COUNT(*) FROM raw_orders WHERE deleted_at IS NOT NULL").fetchone()[0]
                )
            else:
                active_cnt, active_booked = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(order_cents), 0) FROM raw_orders"
                ).fetchone()
                total_deleted = 0
            baseline["active_order_count"] = int(active_cnt)
            baseline["active_booked_cents"] = float(active_booked)
            baseline["raw_soft_deleted_rows"] = total_deleted

            if "raw_payments" in existing_tables:
                where_active = "WHERE o.deleted_at IS NULL" if "deleted_at" in raw_o_cols else ""
                active_paid = conn.execute(
                    f"""
                    SELECT COALESCE(SUM(p.amount_cents), 0)
                    FROM (SELECT DISTINCT order_id FROM raw_orders o {where_active}) ao
                    LEFT JOIN raw_payments p ON ao.order_id = p.order_id
                    """
                ).fetchone()[0]
                baseline["active_paid_cents"] = float(active_paid)

    # Evaluate layer invariants in topological order to pinpoint earliest divergence.
    node_map = {n["name"]: n for n in dag["nodes"]}
    for node in dag["nodes"]:
        name = node["name"]
        info = layers.get(name, {})
        if not info.get("materialized"):
            continue
        violations: list[str] = []
        rtype = node["resource_type"]
        layer = node["layer"]
        row_count = info["row_count"]
        grain_key = info["grain_key"]
        fanout = info["fanout_ratio"]
        totals = info["totals"]

        # 1. Primary key / grain uniqueness invariant
        if rtype == "seed" and grain_key and fanout > 1.0:
            dist = info["distinct_counts"][grain_key]
            violations.append(
                f"Duplicate primary key in seed '{name}': {row_count} rows for {dist} distinct '{grain_key}' values"
            )
        elif rtype == "model" and grain_key and fanout > 1.0:
            dist = info["distinct_counts"][grain_key]
            violations.append(
                f"Join/grain fanout in '{name}': {row_count} rows for {dist} distinct '{grain_key}' values "
                f"(fanout_ratio={fanout})"
            )

        # 2. Soft-delete filtering invariant at staging layer
        if layer == "staging" and name == "stg_orders":
            if baseline.get("raw_soft_deleted_rows", 0) > 0 and info["soft_deleted_rows"] > 0:
                violations.append(
                    f"Soft-deleted rows leaked into '{name}': {info['soft_deleted_rows']} rows have non-null deleted_at"
                )
            elif (
                "active_booked_cents" in baseline
                and "order_cents" in totals
                and abs(totals["order_cents"] - baseline["active_booked_cents"]) > 1e-6
            ):
                violations.append(
                    f"Active bookings mismatch in '{name}': observed={totals['order_cents']}, "
                    f"expected={baseline['active_booked_cents']}"
                )

        # 3. Metric conservation vs immediate upstream parent(s)
        parents = node_map[name]["depends_on"]
        if layer == "intermediate":
            order_parents = [p for p in parents if p in layers and layers[p].get("materialized")
                             and ("order_cents" in layers[p]["totals"] or "booked_cents" in layers[p]["totals"])]
            if order_parents and "booked_cents" in totals:
                p_name = order_parents[0]
                p_totals = layers[p_name]["totals"]
                parent_booked = p_totals.get("booked_cents", p_totals.get("order_cents"))
                if parent_booked is not None and abs(totals["booked_cents"] - parent_booked) > 1e-6:
                    violations.append(
                        f"booked_cents diverged from upstream '{p_name}' in '{name}': "
                        f"observed={totals['booked_cents']}, upstream={parent_booked}"
                    )
        elif layer == "mart":
            int_parents = [p for p in parents if p in layers and layers[p].get("materialized")]
            if int_parents:
                p_name = int_parents[0]
                p_totals = layers[p_name]["totals"]
                if "booked_cents" in totals and "booked_cents" in p_totals:
                    if abs(totals["booked_cents"] - p_totals["booked_cents"]) > 1e-6:
                        violations.append(
                            f"booked_cents diverged from upstream '{p_name}' in '{name}': "
                            f"observed={totals['booked_cents']}, upstream={p_totals['booked_cents']}"
                        )
                if "paid_cents" in totals and "paid_cents" in p_totals:
                    if abs(totals["paid_cents"] - p_totals["paid_cents"]) > 1e-6:
                        violations.append(
                            f"paid_cents diverged from upstream '{p_name}' in '{name}': "
                            f"observed={totals['paid_cents']}, upstream={p_totals['paid_cents']}"
                        )

        info["violations"] = violations
        if violations:
            divergences.append({
                "node": name,
                "layer": layer,
                "resource_type": rtype,
                "violations": violations,
            })

    earliest = divergences[0]["node"] if divergences else None
    return {
        "layers": layers,
        "earliest_divergence": earliest,
        "divergences": divergences,
        "baseline": baseline,
    }


def inspect_git_changes(
    project_dir: str | Path,
    max_commits: int = 5,
    rel_path: str = "",
) -> list[dict[str, Any]]:
    """Safely read recent git commit history for project_dir (returns [] outside a git repo)."""
    root = Path(project_dir).resolve()
    if not root.exists():
        return []
    try:
        probe = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if probe.returncode != 0 or probe.stdout.strip().lower() != "true":
        return []

    cmd = [
        "git",
        "-C",
        str(root),
        "log",
        f"-n{max(1, min(int(max_commits), 50))}",
        "--name-status",
        "--pretty=format:__COMMIT__%H|%an|%aI|%s",
    ]
    if rel_path:
        clean_rel = rel_path.strip()
        if clean_rel.startswith("-") or ".." in Path(clean_rel).parts:
            raise ValueError(f"Unsafe relative path for git inspection: {rel_path!r}")
        cmd.extend(["--", clean_rel])

    try:
        log = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if log.returncode != 0 or not log.stdout.strip():
        return []

    commits: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in log.stdout.splitlines():
        if line.startswith("__COMMIT__"):
            if current is not None:
                commits.append(current)
            parts = line[len("__COMMIT__"):].split("|", 3)
            sha = parts[0] if len(parts) > 0 else ""
            current = {
                "sha": sha,
                "short_sha": sha[:8],
                "author": parts[1] if len(parts) > 1 else "",
                "date": parts[2] if len(parts) > 2 else "",
                "subject": parts[3] if len(parts) > 3 else "",
                "files": [],
            }
        elif current is not None and line.strip():
            tokens = line.split("\t")
            if len(tokens) >= 2:
                current["files"].append({"status": tokens[0], "path": tokens[-1]})
    if current is not None:
        commits.append(current)
    return commits


def _analyze_model_ast(
    model_name: str,
    sql: str,
    layers: dict[str, dict[str, Any]],
) -> list[str]:
    """Run SQLGlot AST anti-pattern checks on a single model's SQL."""
    findings: list[str] = []
    if not sql:
        return findings
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return findings

    ctes = {cte.alias.lower(): cte.this for cte in tree.find_all(exp.CTE) if cte.alias}
    where_clause = tree.args.get("where")

    # 1. Check unaggregated 1-to-many join fanout
    aliases: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tname = tbl.name.lower()
        if tname in layers:
            aliases[tbl.alias_or_name.lower()] = tname

    for join in tree.find_all(exp.Join):
        right_tbl = join.this
        if isinstance(right_tbl, exp.Table):
            r_name = right_tbl.name.lower()
            if r_name in ctes:
                continue  # pre-aggregated CTE
            on_clause = join.args.get("on")
            if on_clause and r_name in layers and layers[r_name].get("materialized"):
                for eq in on_clause.find_all(exp.EQ):
                    if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                        rk = eq.right.name.lower()
                        lk = eq.left.name.lower()
                        key = rk if rk == lk else rk
                        r_info = layers[r_name]
                        r_rows = r_info.get("row_count", 0)
                        r_dist = r_info.get("distinct_counts", {}).get(key)
                        if r_dist and r_rows > r_dist:
                            findings.append(
                                f"AST anti-pattern in '{model_name}': direct join to '{r_name}' on '{key}' "
                                f"without pre-aggregation ({r_rows} rows for {r_dist} distinct '{key}' values) "
                                "causes 1-to-many join fanout."
                            )

    # 2. Check missing deleted_at IS NULL filter when upstream has soft-deleted rows
    direct_tables = [t.name.lower() for t in tree.find_all(exp.Table) if t.name.lower() in layers]
    if not list(tree.find_all(exp.Join)) and len(direct_tables) == 1:
        parent_name = direct_tables[0]
        p_info = layers.get(parent_name, {})
        if p_info.get("soft_deleted_rows", 0) > 0:
            where_cols = {c.name.lower() for c in where_clause.find_all(exp.Column)} if where_clause else set()
            if "deleted_at" not in where_cols:
                findings.append(
                    f"AST anti-pattern in '{model_name}': selects from '{parent_name}' which contains "
                    f"{p_info['soft_deleted_rows']} soft-deleted rows, without filtering deleted_at IS NULL."
                )

    # 3. Check WHERE clause filtering out negative/zero payment rows (refund/unmatched leakage)
    if where_clause is not None:
        for pred in where_clause.find_all((exp.GT, exp.GTE)):
            cols = [c.name.lower() for c in pred.find_all(exp.Column)]
            lits = [lit.name for lit in pred.find_all(exp.Literal) if lit.is_number]
            if any(c in {"paid_cents", "amount_cents", "net_paid_cents"} for c in cols) and "0" in lits:
                findings.append(
                    f"AST anti-pattern in '{model_name}': WHERE predicate ({pred.sql(dialect='duckdb')}) "
                    "drops refunds (negative amounts) and unpaid rows (0 / NULL)."
                )

    return findings


def localize_root_cause(
    project_dir: str | Path,
    target_model: str = "mart_daily_revenue",
    target_column: str = "booked_cents",
) -> dict[str, Any]:
    """Localize root cause across a multi-layer dbt DAG combining 5 independent signals."""
    root = Path(project_dir)
    dag = parse_dbt_dag(root)
    invariants = probe_layer_invariants(root, dag)
    git_commits = inspect_git_changes(root)

    manifest = json.loads((root / "target" / "manifest.json").read_text(encoding="utf-8"))
    manifest_nodes = manifest.get("nodes", {})
    model_sqls = {
        meta["name"]: _normalize_model_sql(meta, root)
        for meta in manifest_nodes.values()
        if meta.get("resource_type") == "model"
    }

    node_names = [n["name"] for n in dag["nodes"]]
    node_by_name = {n["name"]: n for n in dag["nodes"]}
    ancestors = _ancestors_map(node_names, dag["edges"])
    descendants = _descendants_map(node_names, dag["edges"])

    try:
        col_lineage = trace_column_lineage(root, target_model, target_column)
    except Exception:
        col_lineage = []
    lineage_models = {entry["model"] for entry in col_lineage}

    scope_nodes = ancestors.get(target_model, set()) | {target_model}
    ordered_scope = [n["name"] for n in dag["nodes"] if n["name"] in scope_nodes]

    # AST analysis per model in scope
    ast_findings: dict[str, list[str]] = {}
    for name in ordered_scope:
        if node_by_name[name]["resource_type"] == "model":
            ast_findings[name] = _analyze_model_ast(name, model_sqls.get(name, ""), invariants["layers"])

    # Recent git modifications matching node files
    git_touched: dict[str, list[str]] = {}
    for commit in git_commits:
        for fentry in commit.get("files", []):
            fpath = fentry["path"].replace("\\", "/")
            for name in ordered_scope:
                npath = node_by_name[name].get("path", "").replace("\\", "/")
                if npath and (fpath == npath or fpath.endswith("/" + npath) or fpath.endswith(f"/{name}.sql")):
                    git_touched.setdefault(name, []).append(f"{commit['short_sha']}: {commit['subject']}")

    evidence: list[str] = []

    # 1. Check upstream seed corruption first (never edit SQL models when raw source is corrupted).
    corrupted_seeds = [
        name for name in ordered_scope
        if node_by_name[name]["resource_type"] == "seed"
        and (
            node_by_name[name]["status"] == "source_corrupted"
            or bool(invariants["layers"].get(name, {}).get("violations"))
        )
    ]

    culprit_node: str | None = None
    culprit_type = "none"
    recommended_action = "no_change"
    confidence = 0.99

    if corrupted_seeds:
        culprit_node = corrupted_seeds[0]
        culprit_type = "seed"
        recommended_action = "block_upstream"
        confidence = 0.98
        ninfo = node_by_name[culprit_node]
        if ninfo["failed_tests"]:
            evidence.append(f"Upstream seed '{culprit_node}' failed dbt tests: {', '.join(ninfo['failed_tests'])}")
        for v in invariants["layers"].get(culprit_node, {}).get("violations", []):
            evidence.append(v)
        skipped = [n["name"] for n in dag["nodes"] if n["status"] == "skipped"]
        if skipped:
            evidence.append(f"Downstream nodes skipped due to source failure: {', '.join(skipped)}")
    else:
        failing_models = [
            name for name in ordered_scope
            if node_by_name[name]["resource_type"] == "model"
            and node_by_name[name]["status"] == "failed"
        ]
        diverging_models = [
            d["node"] for d in invariants["divergences"]
            if d["node"] in scope_nodes and node_by_name[d["node"]]["resource_type"] == "model"
        ]
        ast_models = [name for name in ordered_scope if ast_findings.get(name)]

        if not failing_models and not diverging_models:
            culprit_node = None
            culprit_type = "none"
            recommended_action = "no_change"
            confidence = 0.99
            evidence.append("All dbt tests passed and all DuckDB layer invariants reconciled cleanly.")
        else:
            # Earliest topological model with a confirmed DuckDB invariant divergence takes priority,
            # falling back to earliest failing dbt model, then earliest AST anti-pattern model.
            if diverging_models:
                culprit_node = diverging_models[0]
            elif failing_models:
                culprit_node = failing_models[0]
            else:
                culprit_node = ast_models[0]

            culprit_type = "model"
            recommended_action = "repair"

            score = 0.55
            if culprit_node in diverging_models:
                score += 0.22
                for v in invariants["layers"].get(culprit_node, {}).get("violations", []):
                    evidence.append(f"Earliest DuckDB invariant divergence: {v}")
            if culprit_node in failing_models:
                score += 0.14
                ninfo = node_by_name[culprit_node]
                tests_hit = ninfo["failed_tests"] + ninfo["warned_tests"]
                evidence.append(f"Direct dbt test failure/warning on '{culprit_node}': {', '.join(tests_hit)}")
            if ast_findings.get(culprit_node):
                score += 0.06
                evidence.extend(ast_findings[culprit_node])
            if culprit_node in lineage_models:
                score += 0.02
                evidence.append(
                    f"SQLGlot lineage confirms '{culprit_node}' feeds '{target_model}.{target_column}'."
                )
            if git_touched.get(culprit_node):
                score += 0.01
                evidence.append(f"Recent git changes in '{culprit_node}': {', '.join(git_touched[culprit_node])}")
            confidence = round(min(score, 0.99), 4)

    # Build UI-ready dag_graph with status in {healthy, culprit, downstream_impacted, source_corrupted}
    impacted = descendants.get(culprit_node, set()) if culprit_node else set()
    ui_nodes: list[dict[str, Any]] = []
    for node in dag["nodes"]:
        name = node["name"]
        if culprit_node and name == culprit_node:
            ui_status = "source_corrupted" if culprit_type == "seed" else "culprit"
        elif name in impacted:
            ui_status = "downstream_impacted"
        else:
            ui_status = "healthy"
        ui_nodes.append({
            "id": name,
            "name": name,
            "resource_type": node["resource_type"],
            "layer": node["layer"],
            "path": node["path"],
            "status": ui_status,
            "dbt_status": node["status"],
            "failed_tests": node["failed_tests"],
            "warned_tests": node["warned_tests"],
        })

    return {
        "culprit_node": culprit_node,
        "culprit_type": culprit_type,
        "confidence": confidence,
        "recommended_action": recommended_action,
        "evidence": evidence,
        "column_lineage": col_lineage,
        "dag_graph": {
            "nodes": ui_nodes,
            "edges": dag["edges"],
        },
        "invariants": invariants,
    }


def evaluate_rca_localization() -> dict[str, Any]:
    """Run real dbt build + localize_root_cause across all 5 fault modes and measure accuracy."""
    expected = {
        "int_fanout": ("int_order_payments", "model", "repair"),
        "mart_refund_filter": ("mart_daily_revenue", "model", "repair"),
        "stg_soft_delete": ("stg_orders", "model", "repair"),
        "raw_source_duplicate": ("raw_orders", "seed", "block_upstream"),
        "healthy": (None, "none", "no_change"),
    }

    cases: list[dict[str, Any]] = []
    correct = 0
    for fault in FAULT_MODES:
        exp_node, exp_type, exp_action = expected[fault]
        with tempfile.TemporaryDirectory(prefix=f"faultline_rca_{fault}_") as tmp:
            project = build_multilayer_dag_project(Path(tmp) / "dag", fault=fault)
            build_proc = run_dbt_build(project)
            rca = localize_root_cause(project, target_model="mart_daily_revenue", target_column="booked_cents")
            matched = (
                rca["culprit_node"] == exp_node
                and rca["culprit_type"] == exp_type
                and rca["recommended_action"] == exp_action
            )
            if matched:
                correct += 1
            cases.append({
                "fault": fault,
                "dbt_returncode": build_proc.returncode,
                "expected": {
                    "culprit_node": exp_node,
                    "culprit_type": exp_type,
                    "recommended_action": exp_action,
                },
                "actual": {
                    "culprit_node": rca["culprit_node"],
                    "culprit_type": rca["culprit_type"],
                    "recommended_action": rca["recommended_action"],
                    "confidence": rca["confidence"],
                },
                "correct": matched,
                "evidence": rca["evidence"],
                "column_lineage": rca["column_lineage"],
                "dag_graph": rca["dag_graph"],
                "invariants": rca["invariants"],
            })

    total = len(FAULT_MODES)
    return {
        "total": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "cases": cases,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run multi-layer dbt DAG root cause localization.")
    parser.add_argument("--output", help="Write JSON evaluation report to this path.")
    args = parser.parse_args(argv)

    summary = evaluate_rca_localization()
    rendered = json.dumps(summary, indent=2) + "\n"
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
