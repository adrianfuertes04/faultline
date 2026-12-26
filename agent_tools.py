"""Active MCP investigation tools and LangGraph RCA repair agent for Faultline."""
from __future__ import annotations

import datetime
from decimal import Decimal
import difflib
import json
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable, TypedDict

import duckdb
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
import sqlglot
from sqlglot import exp

from rca import (
    inspect_git_changes,
    localize_root_cause,
    parse_dbt_dag,
    run_dbt_build,
    trace_column_lineage,
)

SERVER = FastMCP("FaultlineActiveTools")

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REF_RE = re.compile(r"\{\{\s*ref\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\)\s*\}\}")

_SANDBOX_ALLOWED_NODES = set(
    """select from table identifier column alias group where distinct star
    count sum avg min max coalesce nullif join eq neq gt gte lt lte and or is not null
    literal tablealias subquery paren cast trycast datatype with cte window anonymous qualify
    order ordered over partition case if mul div add sub neg in interval var boolean
    rownumber abs having like ilike between union tuple bracket concat lower upper round
    extract datepart isdistinctfrom""".split()
)

_QUERY_ALLOWED_NODES = _SANDBOX_ALLOWED_NODES | {"limit", "offset"}

_FORBIDDEN_FUNCTIONS = {
    "read_csv",
    "read_csv_auto",
    "read_parquet",
    "read_json",
    "read_json_auto",
    "read_ndjson",
    "read_ndjson_auto",
    "read_text",
    "read_blob",
    "glob",
    "getenv",
    "duckdb_secrets",
    "duckdb_settings",
    "duckdb_extensions",
    "pragma_database_list",
    "system",
    "load",
    "install",
    "attach",
    "copy",
}


def _validate_identifier(name: str, kind: str = "identifier") -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQL {kind}: {name!r}")
    return name


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value.isoformat()
    return str(value)


def _check_select_ast(sql: str, allowed_nodes: set[str], max_len: int = 4000) -> exp.Select:
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("SQL query must be a non-empty string")
    if len(sql) > max_len:
        raise ValueError(f"SQL query exceeds {max_len} characters")
    if ";" in sql:
        raise ValueError("Semicolons and multi-statement SQL are not allowed")

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f"Invalid DuckDB SQL: {exc}") from exc

    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Only a single SELECT statement is allowed")

    tree = statements[0]
    for node in tree.walk():
        if node.key not in allowed_nodes:
            raise ValueError(f"Disallowed SQL construct: {node.key}")
        if isinstance(node, exp.Anonymous):
            fn_name = (node.name or "").lower()
            if fn_name in _FORBIDDEN_FUNCTIONS or fn_name.startswith("read_") or fn_name.startswith("pragma_"):
                raise ValueError(f"Disallowed SQL function: {fn_name}")
        if isinstance(node, exp.Func):
            fn_name = node.sql_name().lower()
            if fn_name in _FORBIDDEN_FUNCTIONS or fn_name.startswith("read_") or fn_name.startswith("pragma_"):
                raise ValueError(f"Disallowed SQL function: {fn_name}")
        node.comments = None

    return tree


def _discover_project_relations(project_dir: Path) -> set[str]:
    relations: set[str] = set()
    seeds_dir = project_dir / "seeds"
    if seeds_dir.is_dir():
        for csv_path in seeds_dir.glob("*.csv"):
            relations.add(csv_path.stem.lower())
    models_dir = project_dir / "models"
    if models_dir.is_dir():
        for sql_path in models_dir.rglob("*.sql"):
            relations.add(sql_path.stem.lower())
    manifest_path = project_dir / "target" / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for meta in manifest.get("nodes", {}).values():
            if meta.get("resource_type") in {"seed", "model"}:
                relations.add(meta["name"].lower())
    return relations


def _validate_candidate_model_sql(project_dir: Path, model_name: str, candidate_sql: str) -> str:
    """Validate candidate model SQL via SQLGlot allowlist and emit clean dbt ref() SQL."""
    _validate_identifier(model_name, "model_name")
    if not isinstance(candidate_sql, str) or not candidate_sql.strip():
        raise ValueError("candidate_sql must be a non-empty string")
    if ";" in candidate_sql:
        raise ValueError("Semicolons are not allowed in candidate model SQL")

    known_relations = _discover_project_relations(project_dir) - {model_name.lower()}

    def _strip_ref(match: re.Match[str]) -> str:
        ref_name = match.group(1).lower()
        if ref_name not in known_relations:
            raise ValueError(f"Unknown dbt ref target: {ref_name!r}")
        return ref_name

    plain_sql = _REF_RE.sub(_strip_ref, candidate_sql)
    if "{" in plain_sql or "}" in plain_sql:
        raise ValueError("Only valid {{ ref('<relation>') }} Jinja expressions are allowed")

    tree = _check_select_ast(plain_sql, _SANDBOX_ALLOWED_NODES, max_len=4000)
    if tree.args.get("order") or tree.args.get("limit"):
        raise ValueError("Top-level ORDER BY or LIMIT is not allowed in dbt models")

    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    allowed_tables = known_relations | cte_names
    tables = list(tree.find_all(exp.Table))
    if not tables:
        raise ValueError("Candidate SQL must reference at least one upstream relation")

    for tbl in tables:
        tname = tbl.name.lower()
        if len(tbl.parts) != 1 or tname not in allowed_tables:
            raise ValueError(f"Table out of scope for model '{model_name}': {tbl.sql(dialect='duckdb')}")

    rendered_check = tree.sql(dialect="duckdb", pretty=True)
    if any(ch in rendered_check for ch in "{};"):
        raise ValueError("Unexpected template or statement delimiter in candidate SQL")

    for tbl in tables:
        tname = tbl.name.lower()
        if tname in known_relations and tname not in cte_names:
            tbl.set("this", exp.Identifier(this="{{ ref('" + tname + "') }}", quoted=False))

    return tree.sql(dialect="duckdb", pretty=True) + "\n"


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_dag_lineage(
    project_dir: str,
    target_model: str = "mart_daily_revenue",
    target_column: str = "booked_cents",
) -> dict[str, Any]:
    """Return dbt DAG topology, test statuses, and SQLGlot column lineage for target_model.target_column."""
    _validate_identifier(target_model, "target_model")
    _validate_identifier(target_column, "target_column")
    root = Path(project_dir)
    dag = parse_dbt_dag(root)
    col_lineage = trace_column_lineage(root, target_model, target_column)

    upstream = sorted({e["source"] for e in dag["edges"] if e["target"] == target_model})
    downstream = sorted({e["target"] for e in dag["edges"] if e["source"] == target_model})
    return {
        "target_model": target_model,
        "target_column": target_column,
        "column_lineage": col_lineage,
        "upstream_models": upstream,
        "downstream_models": downstream,
        "nodes": dag["nodes"],
        "edges": dag["edges"],
        "tests": dag["tests"],
    }


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=True))
def query_duckdb_sample(
    project_dir: str,
    sql: str,
    limit: int = 10,
) -> dict[str, Any]:
    """Run a strict read-only single-SELECT DuckDB query against lab.duckdb (hard cap limit <= 20)."""
    if int(limit) < 1:
        raise ValueError("limit must be >= 1")
    effective_limit = min(int(limit), 20)

    tree = _check_select_ast(sql, _QUERY_ALLOWED_NODES, max_len=2400)
    clean_sql = tree.sql(dialect="duckdb")
    db_path = Path(project_dir) / "lab.duckdb"
    if not db_path.is_file():
        raise FileNotFoundError(f"DuckDB database not found: {db_path}")

    wrapped = f"SELECT * FROM ({clean_sql}) AS _faultline_sample LIMIT {effective_limit}"
    with duckdb.connect(str(db_path), read_only=True) as conn:
        conn.execute("SET enable_external_access = false")
        cur = conn.execute(wrapped)
        columns = [d[0] for d in (cur.description or [])]
        raw_rows = cur.fetchall()

    rows = [
        {col: _json_safe(val) for col, val in zip(columns, row)}
        for row in raw_rows
    ]
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "limit": effective_limit,
    }


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=True))
def inspect_git_history(
    project_dir: str,
    rel_path: str = "",
    limit: int = 5,
) -> dict[str, Any]:
    """Read recent git commit history for project_dir (optionally scoped to rel_path)."""
    commits = inspect_git_changes(project_dir, max_commits=limit, rel_path=rel_path)
    return {
        "project_dir": str(project_dir),
        "rel_path": rel_path,
        "is_git_repo": bool(commits),
        "commits": commits,
    }


@SERVER.tool(annotations=ToolAnnotations(readOnlyHint=True))
def profile_join_cardinality(
    project_dir: str,
    left_table: str,
    right_table: str,
    join_key: str,
) -> dict[str, Any]:
    """Profile join cardinality, fanout multiplier, and unmatched keys in read-only DuckDB."""
    lt = _validate_identifier(left_table, "left_table")
    rt = _validate_identifier(right_table, "right_table")
    jk = _validate_identifier(join_key, "join_key")

    db_path = Path(project_dir) / "lab.duckdb"
    if not db_path.is_file():
        raise FileNotFoundError(f"DuckDB database not found: {db_path}")

    with duckdb.connect(str(db_path), read_only=True) as conn:
        conn.execute("SET enable_external_access = false")
        tables = {
            r[0].lower()
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        }
        for tbl in (lt, rt):
            if tbl.lower() not in tables:
                raise ValueError(f"Table not found in lab.duckdb: {tbl!r}")
            cols = {r[0].lower() for r in conn.execute(f'DESCRIBE "{tbl}"').fetchall()}
            if jk.lower() not in cols:
                raise ValueError(f"Join key {jk!r} not found in table {tbl!r}")

        left_rows, left_distinct, left_nulls = conn.execute(
            f'SELECT COUNT(*), COUNT(DISTINCT "{jk}"), COUNT(*) - COUNT("{jk}") FROM "{lt}"'
        ).fetchone()
        right_rows, right_distinct, right_nulls = conn.execute(
            f'SELECT COUNT(*), COUNT(DISTINCT "{jk}"), COUNT(*) - COUNT("{jk}") FROM "{rt}"'
        ).fetchone()
        joined_rows = int(
            conn.execute(
                f'SELECT COUNT(*) FROM "{lt}" l LEFT JOIN "{rt}" r ON l."{jk}" = r."{jk}"'
            ).fetchone()[0]
        )
        matched_left_keys = int(
            conn.execute(
                f'SELECT COUNT(DISTINCT l."{jk}") FROM "{lt}" l INNER JOIN "{rt}" r ON l."{jk}" = r."{jk}"'
            ).fetchone()[0]
        )
        unmatched_left_keys = int(
            conn.execute(
                f'SELECT COUNT(DISTINCT l."{jk}") FROM "{lt}" l '
                f'LEFT JOIN "{rt}" r ON l."{jk}" = r."{jk}" WHERE l."{jk}" IS NOT NULL AND r."{jk}" IS NULL'
            ).fetchone()[0]
        )
        unmatched_right_keys = int(
            conn.execute(
                f'SELECT COUNT(DISTINCT r."{jk}") FROM "{rt}" r '
                f'LEFT JOIN "{lt}" l ON l."{jk}" = r."{jk}" WHERE r."{jk}" IS NOT NULL AND l."{jk}" IS NULL'
            ).fetchone()[0]
        )
        max_right_per_key_row = conn.execute(
            f'SELECT COALESCE(MAX(cnt), 0) FROM (SELECT COUNT(*) AS cnt FROM "{rt}" '
            f'WHERE "{jk}" IS NOT NULL GROUP BY "{jk}") t'
        ).fetchone()
        max_right_per_key = int(max_right_per_key_row[0]) if max_right_per_key_row else 0

    left_rows = int(left_rows)
    left_distinct = int(left_distinct)
    right_rows = int(right_rows)
    right_distinct = int(right_distinct)
    fanout_multiplier = round(joined_rows / left_rows, 4) if left_rows > 0 else 0.0

    if left_rows == 0 or right_rows == 0:
        cardinality = "empty"
    else:
        left_unique = left_rows == left_distinct
        right_unique = right_rows == right_distinct
        if left_unique and right_unique:
            cardinality = "1:1"
        elif left_unique and not right_unique:
            cardinality = "1:many"
        elif not left_unique and right_unique:
            cardinality = "many:1"
        else:
            cardinality = "many:many"

    return {
        "left_table": lt,
        "right_table": rt,
        "join_key": jk,
        "left_rows": left_rows,
        "left_distinct_keys": left_distinct,
        "left_null_keys": int(left_nulls),
        "right_rows": right_rows,
        "right_distinct_keys": right_distinct,
        "right_null_keys": int(right_nulls),
        "joined_rows": joined_rows,
        "fanout_multiplier": fanout_multiplier,
        "matched_left_keys": matched_left_keys,
        "unmatched_left_keys": unmatched_left_keys,
        "unmatched_right_keys": unmatched_right_keys,
        "max_right_per_key": max_right_per_key,
        "cardinality": cardinality,
    }


@SERVER.tool()
def run_dbt_sandbox(
    project_dir: str,
    model_name: str,
    candidate_sql: str,
) -> dict[str, Any]:
    """Validate candidate SQL and test it in an isolated temporary copy via dbt build without mutating project_dir."""
    _validate_identifier(model_name, "model_name")
    root = Path(project_dir)
    target_model_path = root / "models" / f"{model_name}.sql"
    if not target_model_path.is_file():
        raise FileNotFoundError(f"Model file not found: {target_model_path}")

    validated_sql = _validate_candidate_model_sql(root, model_name, candidate_sql)

    with tempfile.TemporaryDirectory(prefix="faultline_sandbox_") as tmp:
        sandbox = Path(tmp) / "project"
        shutil.copytree(
            root,
            sandbox,
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*", ".user.yml", "dbt_packages"),
        )
        (sandbox / "models" / f"{model_name}.sql").write_text(
            validated_sql, encoding="utf-8", newline="\n"
        )
        proc = run_dbt_build(sandbox)
        dag = parse_dbt_dag(sandbox)

    tests_summary: dict[str, dict[str, Any]] = {}
    failed_tests: list[str] = []
    warned_tests: list[str] = []
    for tname, tinfo in sorted(dag["tests"].items()):
        tests_summary[tname] = {
            "status": tinfo["status"],
            "failures": tinfo["failures"],
        }
        if tinfo["status"] in {"fail", "error"}:
            failed_tests.append(tname)
        elif tinfo["status"] == "warn" and tinfo["failures"] > 0:
            warned_tests.append(tname)

    passed = proc.returncode == 0 and not failed_tests and not warned_tests
    return {
        "passed": passed,
        "returncode": proc.returncode,
        "model_name": model_name,
        "validated_sql": validated_sql,
        "tests": tests_summary,
        "failed_tests": failed_tests,
        "warned_tests": warned_tests,
        "error": None if passed else (proc.stderr.strip() or proc.stdout.strip() or None),
    }


def _extract_model_joins(sql: str, known_relations: set[str]) -> list[tuple[str, str, str]]:
    """Extract (left_table, right_table, join_key) triples from a dbt model's SQL."""
    plain = _REF_RE.sub(r"\1", sql)
    try:
        tree = sqlglot.parse_one(plain, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return []

    aliases: dict[str, str] = {}
    for tbl in tree.find_all(exp.Table):
        tname = tbl.name.lower()
        if tname in known_relations:
            aliases[tbl.alias_or_name.lower()] = tname

    pairs: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for join in tree.find_all(exp.Join):
        on_clause = join.args.get("on")
        if on_clause is None:
            continue
        for eq in on_clause.find_all(exp.EQ):
            if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                lt = aliases.get(eq.left.table.lower(), "")
                rt = aliases.get(eq.right.table.lower(), "")
                lk = eq.left.name.lower()
                rk = eq.right.name.lower()
                if lt and rt and lk == rk:
                    triple = (lt, rt, lk)
                    if triple not in seen:
                        seen.add(triple)
                        pairs.append(triple)
    return pairs


class _RCAAgentState(TypedDict, total=False):
    rca: dict[str, Any]
    culprit_node: str | None
    current_sql: str
    lineage: dict[str, Any]
    join_profiles: list[dict[str, Any]]
    git_history: dict[str, Any]
    llm_calls: int
    attempt: int
    candidate_sql: str
    sandbox_result: dict[str, Any]
    previous_feedback: str | None
    report: dict[str, Any]


def run_rca_agent(
    project_dir: str | Path,
    propose_fn: Callable[[dict[str, Any]], str | dict[str, Any]],
    target_model: str = "mart_daily_revenue",
    target_column: str = "booked_cents",
    max_attempts: int = 2,
) -> dict[str, Any]:
    """LangGraph RCA + active tool + sandbox repair orchestrator."""
    from langgraph.graph import END, START, StateGraph

    root = Path(project_dir)
    graph = StateGraph(_RCAAgentState)

    def localize(state: _RCAAgentState) -> dict[str, Any]:
        rca = localize_root_cause(root, target_model=target_model, target_column=target_column)
        return {"rca": rca, "culprit_node": rca["culprit_node"]}

    def route_after_localize(state: _RCAAgentState) -> str:
        action = state["rca"]["recommended_action"]
        if action == "block_upstream":
            return "block_upstream"
        if action == "no_change":
            return "no_change"
        return "gather_evidence"

    def block_upstream(state: _RCAAgentState) -> dict[str, Any]:
        rca = state["rca"]
        return {
            "report": {
                "status": "blocked",
                "culprit_node": rca["culprit_node"],
                "culprit_type": rca["culprit_type"],
                "recommended_action": rca["recommended_action"],
                "confidence": rca["confidence"],
                "llm_calls": 0,
                "patch": None,
                "evidence": rca["evidence"],
                "column_lineage": rca["column_lineage"],
                "dag_graph": rca["dag_graph"],
                "rca": rca,
            }
        }

    def no_change(state: _RCAAgentState) -> dict[str, Any]:
        rca = state["rca"]
        return {
            "report": {
                "status": "no_change",
                "culprit_node": None,
                "culprit_type": "none",
                "recommended_action": "no_change",
                "confidence": rca["confidence"],
                "llm_calls": 0,
                "patch": None,
                "evidence": rca["evidence"],
                "column_lineage": rca["column_lineage"],
                "dag_graph": rca["dag_graph"],
                "rca": rca,
            }
        }

    def gather_evidence(state: _RCAAgentState) -> dict[str, Any]:
        culprit = state["culprit_node"]
        assert culprit is not None
        model_path = root / "models" / f"{culprit}.sql"
        current_sql = model_path.read_text(encoding="utf-8")
        lineage_info = get_dag_lineage(str(root), target_model=target_model, target_column=target_column)
        git_info = inspect_git_history(str(root), rel_path=f"models/{culprit}.sql")

        known_relations = _discover_project_relations(root)
        join_profiles: list[dict[str, Any]] = []
        for lt, rt, jk in _extract_model_joins(current_sql, known_relations):
            try:
                join_profiles.append(profile_join_cardinality(str(root), lt, rt, jk))
            except (ValueError, FileNotFoundError, duckdb.Error):
                continue

        return {
            "current_sql": current_sql,
            "lineage": lineage_info,
            "join_profiles": join_profiles,
            "git_history": git_info,
        }

    def propose_fix(state: _RCAAgentState) -> dict[str, Any]:
        attempt = state.get("attempt", 0) + 1
        context = {
            "culprit_node": state["culprit_node"],
            "current_sql": state["current_sql"],
            "rca": state["rca"],
            "lineage": state["lineage"],
            "join_profiles": state.get("join_profiles", []),
            "git_history": state.get("git_history", {}),
            "attempt": attempt,
            "previous_feedback": state.get("previous_feedback"),
        }
        proposal = propose_fn(context)
        sql = proposal["sql"] if isinstance(proposal, dict) else str(proposal)
        return {
            "attempt": attempt,
            "llm_calls": state.get("llm_calls", 0) + 1,
            "candidate_sql": sql,
        }

    def verify_sandbox(state: _RCAAgentState) -> dict[str, Any]:
        culprit = state["culprit_node"]
        assert culprit is not None
        try:
            sandbox_res = run_dbt_sandbox(str(root), culprit, state["candidate_sql"])
            feedback = None
            if not sandbox_res["passed"]:
                feedback = json.dumps(
                    {
                        "failed_tests": sandbox_res["failed_tests"],
                        "warned_tests": sandbox_res["warned_tests"],
                        "error": sandbox_res["error"],
                    },
                    sort_keys=True,
                )
            return {"sandbox_result": sandbox_res, "previous_feedback": feedback}
        except ValueError as exc:
            return {
                "sandbox_result": {
                    "passed": False,
                    "returncode": -1,
                    "model_name": culprit,
                    "validated_sql": None,
                    "tests": {},
                    "failed_tests": [],
                    "warned_tests": [],
                    "error": str(exc),
                },
                "previous_feedback": str(exc),
            }

    def route_after_verify(state: _RCAAgentState) -> str:
        if state["sandbox_result"]["passed"]:
            return "build_report"
        if state.get("attempt", 0) < max_attempts:
            return "propose_fix"
        return "failed_report"

    def build_report(state: _RCAAgentState) -> dict[str, Any]:
        culprit = state["culprit_node"]
        assert culprit is not None
        rca = state["rca"]
        validated_sql = state["sandbox_result"]["validated_sql"]
        patch = "".join(
            difflib.unified_diff(
                state["current_sql"].splitlines(True),
                validated_sql.splitlines(True),
                fromfile=f"a/models/{culprit}.sql",
                tofile=f"b/models/{culprit}.sql",
            )
        )
        return {
            "report": {
                "status": "review",
                "culprit_node": culprit,
                "culprit_type": rca["culprit_type"],
                "recommended_action": rca["recommended_action"],
                "confidence": rca["confidence"],
                "llm_calls": state.get("llm_calls", 0),
                "patch": patch,
                "validated_sql": validated_sql,
                "sandbox_result": state["sandbox_result"],
                "evidence": rca["evidence"],
                "column_lineage": rca["column_lineage"],
                "join_profiles": state.get("join_profiles", []),
                "dag_graph": rca["dag_graph"],
                "rca": rca,
            }
        }

    def failed_report(state: _RCAAgentState) -> dict[str, Any]:
        rca = state["rca"]
        return {
            "report": {
                "status": "failed",
                "culprit_node": state["culprit_node"],
                "culprit_type": rca["culprit_type"],
                "recommended_action": rca["recommended_action"],
                "confidence": rca["confidence"],
                "llm_calls": state.get("llm_calls", 0),
                "patch": None,
                "sandbox_result": state.get("sandbox_result"),
                "evidence": rca["evidence"],
                "column_lineage": rca["column_lineage"],
                "join_profiles": state.get("join_profiles", []),
                "dag_graph": rca["dag_graph"],
                "rca": rca,
            }
        }

    for fn in (
        localize,
        block_upstream,
        no_change,
        gather_evidence,
        propose_fix,
        verify_sandbox,
        build_report,
        failed_report,
    ):
        graph.add_node(fn.__name__, fn)

    graph.add_edge(START, "localize")
    graph.add_conditional_edges(
        "localize",
        route_after_localize,
        ["block_upstream", "no_change", "gather_evidence"],
    )
    graph.add_edge("block_upstream", END)
    graph.add_edge("no_change", END)
    graph.add_edge("gather_evidence", "propose_fix")
    graph.add_edge("propose_fix", "verify_sandbox")
    graph.add_conditional_edges(
        "verify_sandbox",
        route_after_verify,
        ["build_report", "propose_fix", "failed_report"],
    )
    graph.add_edge("build_report", END)
    graph.add_edge("failed_report", END)

    workflow = graph.compile()
    trace: list[str] = []
    for update in workflow.stream({"llm_calls": 0, "attempt": 0}, stream_mode="updates"):
        for node_name, delta in update.items():
            trace.append(node_name)
            if "report" in delta:
                return {**delta["report"], "trace": trace}

    raise RuntimeError("RCA agent workflow terminated without producing a report")


if __name__ == "__main__":
    SERVER.run(transport="stdio")
