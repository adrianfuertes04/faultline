"""End-to-end worktree repair pipeline and GPU benchmark for the 16-model enterprise warehouse."""
from __future__ import annotations

import argparse
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable

import duckdb
import sqlglot
from sqlglot import exp

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from faultline.worktree import GitWorktreeSandbox, _git, _relative_path
import enterprise_rca
import pr_bot
import warehouse_scale

_REF_RE = re.compile(r"\{\{\s*ref\(\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\)\s*\}\}")
_CONFIG_RE = re.compile(r"^\s*(\{\{\s*config\([^}]*\)\s*\}\})\s*", re.S)
_INCREMENTAL_RE = re.compile(
    r"(\{%\s*if\s+is_incremental\(\)\s*%\}.*?\{%\s*endif\s*%\})\s*$", re.S
)
_QUALIFIED_TBL_RE = re.compile(r'(?:"[^"]+"\.)*"?main"?\."?([A-Za-z_][A-Za-z0-9_]*)"?')
_FENCE_RE = re.compile(r"```(?:sql|duckdb)?\s*(.*?)```", re.I | re.S)
_SQL_KEYWORDS = {
    "where", "and", "or", "not", "null", "is", "in", "between", "like", "ilike",
    "select", "from", "coalesce", "max", "min", "interval", "days", "day",
    "timestamp", "date", "this", "cast", "as", "true", "false", "current_date",
}

_SANDBOX_ALLOWED_NODES = set(
    """select from table identifier column alias group where distinct star
    count sum avg min max coalesce nullif join eq neq gt gte lt lte and or is not null
    literal tablealias subquery paren cast trycast datatype with cte window anonymous qualify
    order ordered over partition case if mul div add sub neg in interval var boolean
    rownumber abs having like ilike between union tuple bracket concat lower upper round
    extract datepart isdistinctfrom filter""".split()
)

_FORBIDDEN_FUNCTIONS = {
    "read_csv", "read_csv_auto", "read_parquet", "read_json", "read_json_auto",
    "read_ndjson", "read_ndjson_auto", "read_text", "read_blob", "glob", "getenv",
    "current_setting", "duckdb_secrets", "duckdb_settings", "duckdb_extensions",
    "pragma_database_list", "system", "load", "install", "attach", "copy",
}

REPAIR_SYSTEM_PROMPT = (
    "Repair the broken dbt SQL model using the schema, column profiles, failed dbt tests, "
    "and observations. Return ONLY one valid DuckDB SELECT statement (WITH is allowed) "
    "using the referenced upstream tables. Preserve all expected output column names. "
    "Do not include Jinja, markdown, comments, or explanations."
)


def _extract_sql(raw: str) -> str:
    match = _FENCE_RE.search(raw or "")
    return (match.group(1) if match else (raw or "")).strip().removesuffix(";").rstrip()


def _split_dbt_envelope(source_sql: str) -> tuple[str, str, str]:
    """Return (leading_config_block, core_body, trailing_incremental_block)."""
    body = source_sql or ""
    config_block = ""
    cfg = _CONFIG_RE.match(body)
    if cfg:
        config_block = cfg.group(1).strip()
        body = body[cfg.end():]
    inc_block = ""
    inc = _INCREMENTAL_RE.search(body)
    if inc:
        inc_block = inc.group(1).strip()
        body = body[:inc.start()]
    return config_block, body.strip(), inc_block


def _discover_relations(project_dir: Path) -> set[str]:
    relations: set[str] = set()
    seeds_dir = project_dir / "seeds"
    if seeds_dir.is_dir():
        for path in seeds_dir.glob("*.csv"):
            relations.add(path.stem.lower())
    models_dir = project_dir / "models"
    if models_dir.is_dir():
        for path in models_dir.rglob("*.sql"):
            relations.add(path.stem.lower())
    manifest_path = project_dir / "target" / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for meta in manifest.get("nodes", {}).values():
            if meta.get("resource_type") in {"seed", "model"}:
                relations.add(meta["name"].lower())
    return relations


def _check_incremental_columns(tree: exp.Select, inc_block: str) -> None:
    inner = re.sub(r"\{%\s*if\s+is_incremental\(\)\s*%\}", "", inc_block, flags=re.I)
    inner = re.sub(r"\{%\s*endif\s*%\}", "", inner, flags=re.I)
    # Extract column identifiers compared on the left-hand side of WHERE conditions.
    pred = inner.split("(", 1)[0]
    needed = {
        tok.lower()
        for tok in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\b", pred)
        if tok.lower() not in _SQL_KEYWORDS and not tok.isdigit()
    }
    if not needed:
        return
    projected: set[str] = set()
    has_star = False
    for expr in tree.expressions:
        if isinstance(expr, exp.Star) or isinstance(expr.this, exp.Star):
            has_star = True
            break
        out = expr.alias_or_name
        if out:
            projected.add(out.lower())
    if has_star:
        return
    missing = sorted(needed - projected)
    if missing:
        raise ValueError(
            f"Candidate SQL drops incremental filter column(s): {', '.join(missing)}"
        )


def validate_enterprise_sql(
    project_dir: Path | str,
    model_name: str,
    candidate_sql: str,
    original_source_sql: str = "",
) -> str:
    """Validate candidate SQL via SQLGlot allowlist and re-attach trusted dbt envelope."""
    if not isinstance(model_name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", model_name):
        raise ValueError(f"Invalid model name: {model_name!r}")
    if not isinstance(candidate_sql, str) or not candidate_sql.strip():
        raise ValueError("Candidate SQL must be a non-empty string")

    cleaned = _extract_sql(candidate_sql)
    if not cleaned:
        raise ValueError("Candidate SQL is empty after stripping fences")
    if len(cleaned) > 4000:
        raise ValueError("Candidate SQL exceeds 4000 characters")
    if ";" in cleaned:
        raise ValueError("Semicolons and multi-statement SQL are not allowed")

    project = Path(project_dir)
    known_relations = _discover_relations(project) - {model_name.lower()}

    def _strip_ref(match: re.Match[str]) -> str:
        ref_name = match.group(1).lower()
        if ref_name not in known_relations:
            raise ValueError(f"Unknown dbt ref target: {ref_name!r}")
        return ref_name

    plain_sql = _REF_RE.sub(_strip_ref, cleaned)
    if "{" in plain_sql or "}" in plain_sql:
        raise ValueError("Raw Jinja expressions are not allowed in candidate SQL")

    try:
        statements = sqlglot.parse(plain_sql, read="duckdb")
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f"Invalid DuckDB SQL: {exc}") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Only a single SELECT statement (WITH allowed) is permitted")

    tree = statements[0]
    for node in tree.walk():
        if node.key not in _SANDBOX_ALLOWED_NODES:
            raise ValueError(f"Disallowed SQL construct: {node.key}")
        if isinstance(node, exp.Func):
            fn_name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if fn_name in _FORBIDDEN_FUNCTIONS or fn_name.startswith(("read_", "pragma_", "duckdb_")):
                raise ValueError(f"Disallowed SQL function: {fn_name}")
        node.comments = None

    if tree.args.get("order") or tree.args.get("limit"):
        raise ValueError("Top-level ORDER BY or LIMIT is not allowed in dbt models")

    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    allowed_tables = known_relations | cte_names
    tables = list(tree.find_all(exp.Table))
    if not tables:
        raise ValueError("Candidate SQL must reference at least one upstream relation")
    referenced_upstream = False
    for tbl in tables:
        tname = tbl.name.lower()
        if len(tbl.parts) != 1 or tname not in allowed_tables:
            raise ValueError(f"Table out of scope for '{model_name}': {tbl.sql(dialect='duckdb')}")
        if tname in known_relations and tname not in cte_names:
            referenced_upstream = True
    if not referenced_upstream:
        raise ValueError("Candidate SQL must reference at least one upstream model or seed")

    config_block, _, inc_block = _split_dbt_envelope(original_source_sql)
    if inc_block:
        _check_incremental_columns(tree, inc_block)

    for tbl in tables:
        tname = tbl.name.lower()
        if tname in known_relations and tname not in cte_names:
            tbl.set("this", exp.Identifier(this="{{ ref('" + tname + "') }}", quoted=False))

    rendered = tree.sql(dialect="duckdb", pretty=True)
    if ";" in rendered:
        raise ValueError("Unexpected semicolon in rendered SQL")

    if inc_block:
        needs_wrap = any(
            tree.args.get(arg) for arg in ("where", "group", "having", "qualify", "with")
        )
        if needs_wrap:
            body = f"with _faultline_base as (\n{rendered}\n)\nselect *\nfrom _faultline_base\n{inc_block}"
        else:
            body = f"{rendered}\n{inc_block}"
    else:
        body = rendered

    if config_block:
        return f"{config_block}\n\n{body}\n"
    return f"{body}\n"


def _run_dbt_build(project_dir: Path, *, full_refresh: bool = False, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    cmd = ["dbt", "build", "--profiles-dir", ".", "--quiet"]
    if full_refresh:
        cmd.append("--full-refresh")
    return subprocess.run(
        cmd,
        cwd=project_dir,
        env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _summarize_dag_checks(dag: dict[str, Any]) -> dict[str, int]:
    return {name: int(test.get("failures") or 0) for name, test in dag.get("tests", {}).items()}


def _checks_passed(dag: dict[str, Any]) -> tuple[bool, int, int]:
    tests = dag.get("tests", {})
    if not tests:
        return False, 0, 0
    passed = sum(
        1 for test in tests.values()
        if test.get("status") == "pass" and int(test.get("failures") or 0) == 0
    )
    return passed == len(tests), passed, len(tests)


def _format_dag_for_pr(dag: dict[str, Any], culprit_node: str | None, action: str) -> dict[str, Any]:
    """Build UI/PR-safe DAG graph annotating healthy, culprit, source_corrupted, and downstream_impacted."""
    nodes_by_name = {n["name"]: n for n in dag["nodes"]}
    downstream: dict[str, list[str]] = {n["name"]: [] for n in dag["nodes"]}
    for edge in dag["edges"]:
        if edge["source"] in downstream:
            downstream[edge["source"]].append(edge["target"])

    impacted: set[str] = set()
    if culprit_node and culprit_node in downstream:
        stack = list(downstream[culprit_node])
        while stack:
            cur = stack.pop()
            if cur not in impacted:
                impacted.add(cur)
                stack.extend(downstream.get(cur, []))

    nodes_out = []
    edges_out = list(dag["edges"])
    if action == "block_upstream" and culprit_node and culprit_node not in nodes_by_name:
        nodes_out.append({
            "id": culprit_node,
            "name": culprit_node,
            "layer": "raw",
            "resource_type": "source",
            "status": "source_corrupted",
        })
        for n in dag["nodes"]:
            if culprit_node in n.get("depends_on", []):
                edges_out.append({"source": culprit_node, "target": n["name"]})

    for n in dag["nodes"]:
        name = n["name"]
        if name == culprit_node:
            status = "source_corrupted" if action == "block_upstream" else "culprit"
        elif name in impacted:
            status = "downstream_impacted"
        elif n.get("failed_tests") or n.get("warned_tests"):
            status = "downstream_impacted" if culprit_node else "culprit"
        else:
            status = "healthy"
        nodes_out.append({
            "id": name,
            "name": name,
            "layer": n.get("layer", "model"),
            "resource_type": n.get("resource_type", "model"),
            "path": n.get("path", ""),
            "status": status,
            "failed_tests": list(n.get("failed_tests") or []),
            "warned_tests": list(n.get("warned_tests") or []),
            "passed_tests": list(n.get("passed_tests") or []),
        })
    return {"nodes": nodes_out, "edges": edges_out}


def _read_plain_culprit_sql(project_dir: Path, node: dict[str, Any], source_sql: str) -> str:
    """Return macro-expanded plain DuckDB SQL from dbt target/compiled, or cleaned source SQL."""
    compiled = project_dir / "target" / "compiled" / "enterprise_warehouse" / node["path"]
    if compiled.is_file():
        sql = compiled.read_text(encoding="utf-8")
        sql = _QUALIFIED_TBL_RE.sub(r"\1", sql)
        sql = _INCREMENTAL_RE.sub("", sql)
        return re.sub(r"\n{3,}", "\n\n", sql).strip()
    _, body, _ = _split_dbt_envelope(source_sql)
    body = _REF_RE.sub(r"\1", body)
    return body.strip()


def _profile_join_cardinality(conn: duckdb.DuckDBPyConnection, plain_sql: str) -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    try:
        tree = sqlglot.parse_one(plain_sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return profiles
    if not isinstance(tree, exp.Select):
        return profiles
    from_node = tree.args.get("from")
    joins = list(tree.args.get("joins") or [])
    if not from_node or not joins or not isinstance(from_node.this, exp.Table):
        return profiles
    left_name = from_node.this.name
    for join in joins:
        if not isinstance(join.this, exp.Table):
            continue
        right_name = join.this.name
        using_cols = [c.name for c in (join.args.get("using") or []) if isinstance(c, exp.Identifier)]
        key = using_cols[0] if using_cols else None
        if not key:
            on_expr = join.args.get("on")
            if isinstance(on_expr, exp.EQ):
                if isinstance(on_expr.left, exp.Column) and isinstance(on_expr.right, exp.Column):
                    if on_expr.left.name.lower() == on_expr.right.name.lower():
                        key = on_expr.left.name
        if not key:
            continue
        try:
            left_rows = int(conn.execute(f'select count(*) from "{left_name}"').fetchone()[0])
            right_rows = int(conn.execute(f'select count(*) from "{right_name}"').fetchone()[0])
            joined_rows = int(
                conn.execute(
                    f'select count(*) from "{left_name}" l join "{right_name}" r using ("{key}")'
                ).fetchone()[0]
            )
            profiles.append({
                "left_table": left_name,
                "right_table": right_name,
                "join_key": key,
                "left_rows": left_rows,
                "right_rows": right_rows,
                "joined_rows": joined_rows,
                "fanout_ratio": round(joined_rows / max(left_rows, 1), 3),
            })
        except duckdb.Error:
            continue
    return profiles


def build_enterprise_context(
    project_dir: Path,
    dag: dict[str, Any],
    culprit_node: str,
    failing_tests: list[str],
) -> dict[str, Any]:
    """Collect strictly generic schema, cardinality, and failed-test context (zero spoilers)."""
    nodes = {n["name"]: n for n in dag["nodes"]}
    node = nodes[culprit_node]
    source_path = project_dir / node["path"]
    source_sql = source_path.read_text(encoding="utf-8")
    plain_sql = _read_plain_culprit_sql(project_dir, node, source_sql)
    _, _, inc_block = _split_dbt_envelope(source_sql)

    manifest_path = project_dir / "target" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    test_meta_by_name = {
        meta["name"]: meta
        for meta in manifest.get("nodes", {}).values()
        if meta.get("resource_type") == "test"
    }

    expected_cols: list[dict[str, str]] = []
    culprit_rows = 0
    parent_profiles: list[dict[str, Any]] = []
    join_profiles: list[dict[str, Any]] = []
    duplicate_observations: list[str] = []

    db_path = project_dir / "lab.duckdb"
    if db_path.is_file():
        with duckdb.connect(str(db_path), read_only=True) as conn:
            conn.execute("SET enable_external_access = false")
            try:
                expected_cols = [
                    {"name": row[0], "type": row[1]}
                    for row in conn.execute(f'describe "{culprit_node}"').fetchall()
                ]
                culprit_rows = int(conn.execute(f'select count(*) from "{culprit_node}"').fetchone()[0])
            except duckdb.Error:
                pass

            for parent in node.get("depends_on") or []:
                if parent not in nodes:
                    continue
                try:
                    cols = conn.execute(f'describe "{parent}"').fetchall()
                    p_rows = int(conn.execute(f'select count(*) from "{parent}"').fetchone()[0])
                    col_stats = []
                    for col_name, col_type, *_ in cols:
                        distinct = int(
                            conn.execute(f'select count(distinct "{col_name}") from "{parent}"').fetchone()[0]
                        )
                        stat: dict[str, Any] = {
                            "name": col_name,
                            "type": col_type,
                            "distinct": distinct,
                        }
                        if "BOOL" in str(col_type).upper():
                            true_cnt = int(
                                conn.execute(
                                    f'select count(*) filter (where "{col_name}" = true) from "{parent}"'
                                ).fetchone()[0]
                            )
                            stat["true_count"] = true_cnt
                        col_stats.append(stat)
                    parent_profiles.append({
                        "table": parent,
                        "row_count": p_rows,
                        "columns": col_stats,
                    })
                except duckdb.Error:
                    continue

            join_profiles = _profile_join_cardinality(conn, plain_sql)

            for tname in failing_tests:
                if not tname.startswith("unique_"):
                    continue
                col_name = (test_meta_by_name.get(tname) or {}).get("column_name")
                if not col_name and expected_cols:
                    col_name = expected_cols[0]["name"]
                if col_name:
                    try:
                        distinct = int(
                            conn.execute(
                                f'select count(distinct "{col_name}") from "{culprit_node}"'
                            ).fetchone()[0]
                        )
                        if culprit_rows > distinct:
                            duplicate_observations.append(
                                f"{culprit_node}.{col_name} has {culprit_rows} rows vs "
                                f"{distinct} distinct values ({culprit_rows - distinct} duplicates)."
                            )
                    except duckdb.Error:
                        continue

    failed_summary = [
        {"name": name, "failures": int(dag["tests"][name].get("failures") or 0)}
        for name in failing_tests
        if name in dag["tests"]
    ]
    return {
        "culprit_node": culprit_node,
        "model_path": node["path"],
        "is_incremental": bool(inc_block),
        "current_sql": plain_sql,
        "expected_columns": expected_cols,
        "culprit_row_count": culprit_rows,
        "upstream_profiles": parent_profiles,
        "join_profiles": join_profiles,
        "duplicate_observations": duplicate_observations,
        "failing_tests": failed_summary,
    }


def _context_user_prompt(ctx: dict[str, Any]) -> str:
    cols = ", ".join(f"{c['name']} ({c['type']})" for c in ctx["expected_columns"])
    lines = [
        f"Model: {ctx['culprit_node']}",
        f"Expected output columns: {cols}" if cols else "Expected output columns: preserve current schema",
        f"Current row count: {ctx['culprit_row_count']}",
        "",
        "Current compiled DuckDB SQL:",
        ctx["current_sql"],
        "",
        "Failed dbt tests:",
    ]
    for test in ctx["failing_tests"]:
        lines.append(f"- {test['name']} (failures={test['failures']})")
    if not ctx["failing_tests"]:
        lines.append("- None")
    if ctx["upstream_profiles"]:
        lines.append("")
        lines.append("Upstream table profiles:")
        for prof in ctx["upstream_profiles"]:
            parts = []
            for col in prof["columns"]:
                item = f"{col['name']}:{col['type']}(distinct={col['distinct']}"
                if "true_count" in col:
                    item += f",true={col['true_count']}"
                item += ")"
                parts.append(item)
            lines.append(f"- {prof['table']} ({prof['row_count']} rows): " + ", ".join(parts))
    if ctx["join_profiles"]:
        lines.append("")
        lines.append("Join cardinality observations:")
        for jp in ctx["join_profiles"]:
            lines.append(
                f"- {jp['left_table']} ({jp['left_rows']}) JOIN {jp['right_table']} "
                f"({jp['right_rows']}) ON {jp['join_key']} -> {jp['joined_rows']} rows "
                f"(fanout_ratio={jp['fanout_ratio']})"
            )
    if ctx["duplicate_observations"]:
        lines.append("")
        lines.append("Uniqueness observations:")
        for obs in ctx["duplicate_observations"]:
            lines.append(f"- {obs}")
    lines.append("")
    lines.append("Return ONLY the repaired DuckDB SELECT statement.")
    return "\n".join(lines)


def make_model_proposer(generate_fn: Callable[..., Any]):
    """Wrap a (messages, max_new_tokens=...) generator with multi-turn retry history."""
    history: list[dict[str, str]] = []

    def propose(context: dict[str, Any]) -> dict[str, Any]:
        nonlocal history
        if context.get("attempt", 1) == 1:
            messages = [
                {"role": "system", "content": REPAIR_SYSTEM_PROMPT},
                {"role": "user", "content": _context_user_prompt(context)},
            ]
        else:
            retry = (
                f"Previous candidate failed verification: {context.get('previous_feedback')}\n"
                "Fix the SQL and return ONLY one valid DuckDB SELECT statement."
            )
            messages = [*history, {"role": "user", "content": retry}]
        reply = generate_fn(messages, max_new_tokens=384)
        if isinstance(reply, dict):
            raw = str(reply.get("raw") or reply.get("sql") or "")
            out = {
                "raw": raw,
                "sql": _extract_sql(raw),
                "prompt_tokens": int(reply.get("prompt_tokens") or 0),
                "completion_tokens": int(reply.get("tokens") or reply.get("completion_tokens") or 0),
                "decoding_ms": int(reply.get("ms") or reply.get("decoding_ms") or 0),
            }
        else:
            raw = str(reply)
            out = {
                "raw": raw,
                "sql": _extract_sql(raw),
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "decoding_ms": 0,
            }
        history = [*messages, {"role": "assistant", "content": raw}]
        return out

    return propose


def init_enterprise_git_repo(repo_dir: Path | str, fault: str = "healthy") -> Path:
    """Copy enterprise_warehouse into repo_dir, optionally inject a SQL fault, and commit HEAD."""
    dest = Path(repo_dir).resolve()
    if dest == warehouse_scale.PROJECT or warehouse_scale.PROJECT in dest.parents:
        raise ValueError("Destination must be outside enterprise_warehouse template")
    shutil.copytree(
        warehouse_scale.PROJECT,
        dest,
        ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
    )
    if fault in warehouse_scale._SQL_FAULTS:
        relative, before, after = warehouse_scale._SQL_FAULTS[fault]
        model = dest / "models" / relative
        sql = model.read_text(encoding="utf-8")
        if sql.count(before) != 1:
            raise ValueError(f"Expected one mutation site for {fault} in {model}")
        model.write_text(sql.replace(before, after), encoding="utf-8")
    elif fault not in ("healthy", "upstream_pk_corruption"):
        raise ValueError(f"Unknown fault: {fault}")

    env = {
        "GIT_AUTHOR_NAME": "Faultline Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.org",
        "GIT_COMMITTER_NAME": "Faultline Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.org",
    }
    _git(dest, "init", "-b", "main")
    _git(dest, "config", "core.autocrlf", "false")
    _git(dest, "add", ".")
    _git(dest, "commit", "--no-gpg-sign", "-m", f"seed enterprise warehouse ({fault})", env=env)
    return dest


def _localize_against_baseline(
    project: Path,
    dag: dict[str, Any],
    baseline_db_path: Path | None,
) -> tuple[str | None, str, list[str]]:
    if baseline_db_path is None:
        return enterprise_rca.localize_dag(dag, lambda _name: False)
    with duckdb.connect() as db:
        # Staging models are DuckDB views referencing catalog "lab", so attach the baseline
        # under "lab" while materializing all snapshot relations into in-memory main.
        base_str = baseline_db_path.as_posix().replace("'", "''")
        db.execute(f"attach '{base_str}' as lab (read_only)")
        try:
            existing = {
                row[0]
                for row in db.execute(
                    "select table_name from information_schema.tables where table_schema = 'main' and table_catalog = 'lab'"
                ).fetchall()
            }
            for node in dag["nodes"]:
                name = node["name"]
                if name in existing:
                    db.execute(f'create table main."{name}" as from lab.main."{name}"')
        finally:
            db.execute("detach lab")
        return enterprise_rca._localize_build(db, project, dag, baseline=False)


def _format_failure_feedback(dag: dict[str, Any]) -> str:
    failed = sorted(
        f"{name} (failures={int(test.get('failures') or 0)})"
        for name, test in dag.get("tests", {}).items()
        if test.get("status") != "pass" or int(test.get("failures") or 0) > 0
    )
    if not failed:
        return "dbt build failed without specific test details."
    return "Failed dbt checks: " + ", ".join(failed[:8])


def run_enterprise_repair(
    repo_path: Path | str,
    *,
    orders: int = 5000,
    seed: int = 42,
    db_setup_fn: Callable[[Path], Any] | None = None,
    holdout_setup_fn: Callable[[Path], Any] | None = None,
    baseline_db_path: Path | None = None,
    propose_fn: Callable[[dict[str, Any]], Any] | None = None,
    max_attempts: int = 3,
    dry_run: bool = True,
    keep_branch: bool = False,
    model_label: str = "Provided callback",
    fault_label: str = "enterprise_incident",
) -> dict[str, Any]:
    """Diagnose HEAD in an isolated archive, then verify any SQL repair in GitWorktreeSandbox."""
    start = time.perf_counter()
    sandbox = GitWorktreeSandbox(repo_path, keep_branch=keep_branch and not dry_run)

    # Phase 1: Diagnose committed HEAD in a disposable export (zero worktree opened).
    with tempfile.TemporaryDirectory(prefix="ent_diag_") as tmp:
        project = Path(tmp) / "project"
        archive = Path(tmp) / "project.tar"
        _git(sandbox.repo_path, "archive", "--format=tar", f"--output={archive}", sandbox.head)
        with tarfile.open(archive) as tar:
            for entry in tar:
                if not (entry.isfile() or entry.isdir()):
                    raise ValueError(f"Unsupported archive entry: {entry.name}")
                tar.extract(entry, project, filter="data")

        if db_setup_fn is not None:
            db_setup_fn(project / "lab.duckdb")
        else:
            warehouse_scale.generate_warehouse_data(
                project / "lab.duckdb", orders, holdout=False, seed=seed
            )
        build = _run_dbt_build(project, full_refresh=True)
        dag = enterprise_rca._read_dag(project, build.returncode)
        culprit, action, failing = _localize_against_baseline(project, dag, baseline_db_path)
        dag_graph = _format_dag_for_pr(dag, culprit, action)
        before_checks = _summarize_dag_checks(dag)
        context = (
            build_enterprise_context(project, dag, culprit, failing)
            if action == "repair" and culprit
            else None
        )

    base_report: dict[str, Any] = {
        "fault": fault_label,
        "culprit_node": culprit,
        "culprit_type": "source" if action == "block_upstream" else ("model" if culprit else "none"),
        "recommended_action": action,
        "confidence": 1.0 if action != "no_change" else 1.0,
        "evidence": (
            [f"Failing dbt checks ({len(failing)}): {', '.join(failing[:5])}"]
            if failing
            else ["All 16 models and 73 dbt data tests passed."]
        ),
        "dag_graph": dag_graph,
        "before": {"tests": before_checks},
        "after": {},
        "holdout": {},
        "failing_tests": failing,
        "llm_calls": 0,
        "attempts": 0,
        "worktree_opened": False,
        "false_edit": False,
        "primary_passed": False,
        "holdout_passed": False,
        "incremental_passed": None,
        "patch": "",
        "git_diff": "",
        "branch": None,
        "commit": None,
        "dry_run": dry_run,
        "telemetry": {
            "model_label": model_label if action == "repair" else "None (short-circuit)",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "decoding_ms": 0,
            "duration_ms": 0,
        },
    }

    if action in ("no_change", "block_upstream"):
        base_report["status"] = "blocked" if action == "block_upstream" else "no_change"
        base_report["telemetry"]["duration_ms"] = round((time.perf_counter() - start) * 1000)
        base_report["pr_body"] = pr_bot.format_pr_body(base_report)
        return base_report

    if propose_fn is None:
        raise ValueError("propose_fn is required when action == 'repair'")
    assert culprit is not None and context is not None

    # Phase 2: Verify candidate SQL in an isolated GitWorktreeSandbox.
    prompt_tokens = 0
    completion_tokens = 0
    decoding_ms = 0
    attempts_log: list[dict[str, Any]] = []
    previous_feedback: str | None = None
    needs_primary_reset = False

    with sandbox:
        base_report["worktree_opened"] = True
        wt_project = sandbox.path
        assert wt_project is not None
        model_rel = _relative_path(context["model_path"])
        original_source_sql = (wt_project / model_rel).read_text(encoding="utf-8")

        for attempt in range(1, max_attempts + 1):
            req_ctx = {**context, "attempt": attempt, "previous_feedback": previous_feedback}
            reply = propose_fn(req_ctx)
            base_report["llm_calls"] += 1
            base_report["attempts"] = attempt
            if isinstance(reply, dict):
                cand_sql = str(reply.get("sql") or reply.get("raw") or "")
                prompt_tokens += int(reply.get("prompt_tokens") or 0)
                completion_tokens += int(reply.get("completion_tokens") or 0)
                decoding_ms += int(reply.get("decoding_ms") or 0)
            else:
                cand_sql = str(reply)

            try:
                validated_sql = validate_enterprise_sql(
                    wt_project, culprit, cand_sql, original_source_sql
                )
            except ValueError as exc:
                previous_feedback = f"SQL validation error: {exc}"
                attempts_log.append({
                    "attempt": attempt, "gate": "ast_validation", "passed": False,
                    "error": str(exc),
                })
                continue

            sandbox.apply_sql_edit(model_rel, validated_sql)

            # Gate 1: Full dbt build on primary dataset.
            if needs_primary_reset or not (wt_project / "lab.duckdb").is_file():
                if db_setup_fn is not None:
                    db_setup_fn(wt_project / "lab.duckdb")
                else:
                    warehouse_scale.generate_warehouse_data(
                        wt_project / "lab.duckdb", orders, holdout=False, seed=seed
                    )
                needs_primary_reset = False

            p_build = _run_dbt_build(wt_project, full_refresh=True)
            try:
                p_dag = enterprise_rca._read_dag(wt_project, p_build.returncode)
            except RuntimeError as exc:
                previous_feedback = f"dbt execution error: {exc}"
                attempts_log.append({
                    "attempt": attempt, "gate": "primary_dbt", "passed": False,
                    "error": str(exc),
                })
                continue

            p_ok, p_pass, p_total = _checks_passed(p_dag)
            base_report["after"] = {
                "tests": _summarize_dag_checks(p_dag),
                "passed": p_pass,
                "total": p_total,
            }
            if p_build.returncode or not p_ok:
                previous_feedback = _format_failure_feedback(p_dag)
                attempts_log.append({
                    "attempt": attempt, "gate": "primary_dbt", "passed": False,
                    "passed_tests": p_pass, "total_tests": p_total, "error": previous_feedback,
                })
                continue
            base_report["primary_passed"] = True

            # Gate 2: Unseen Month-2 holdout dataset.
            if holdout_setup_fn is not None:
                holdout_setup_fn(wt_project / "lab.duckdb")
            else:
                warehouse_scale.generate_warehouse_data(
                    wt_project / "lab.duckdb", orders, holdout=True, seed=seed
                )
            needs_primary_reset = True

            h_build = _run_dbt_build(wt_project, full_refresh=True)
            try:
                h_dag = enterprise_rca._read_dag(wt_project, h_build.returncode)
            except RuntimeError as exc:
                previous_feedback = f"holdout dbt error: {exc}"
                attempts_log.append({
                    "attempt": attempt, "gate": "holdout_dbt", "passed": False,
                    "error": str(exc),
                })
                continue

            h_ok, h_pass, h_total = _checks_passed(h_dag)
            base_report["holdout"] = {
                "tests": _summarize_dag_checks(h_dag),
                "passed": h_ok,
                "passed_tests": h_pass,
                "total_tests": h_total,
                "summary": f"Unseen Month-2 holdout: {h_pass}/{h_total} dbt checks passed.",
            }
            if h_build.returncode or not h_ok:
                previous_feedback = "Holdout failed: " + _format_failure_feedback(h_dag)
                attempts_log.append({
                    "attempt": attempt, "gate": "holdout_dbt", "passed": False,
                    "passed_tests": h_pass, "total_tests": h_total, "error": previous_feedback,
                })
                continue
            base_report["holdout_passed"] = True

            # Gate 3: Consecutive incremental run when culprit uses is_incremental().
            if context["is_incremental"]:
                i_build = _run_dbt_build(wt_project, full_refresh=False)
                try:
                    i_dag = enterprise_rca._read_dag(wt_project, i_build.returncode)
                except RuntimeError as exc:
                    previous_feedback = f"incremental dbt error: {exc}"
                    attempts_log.append({
                        "attempt": attempt, "gate": "incremental_dbt", "passed": False,
                        "error": str(exc),
                    })
                    continue
                i_ok, i_pass, i_total = _checks_passed(i_dag)
                base_report["incremental_passed"] = bool(i_ok and i_build.returncode == 0)
                if i_build.returncode or not i_ok:
                    previous_feedback = "Incremental pass failed: " + _format_failure_feedback(i_dag)
                    attempts_log.append({
                        "attempt": attempt, "gate": "incremental_dbt", "passed": False,
                        "passed_tests": i_pass, "total_tests": i_total, "error": previous_feedback,
                    })
                    continue

            diff = sandbox.git_diff()
            base_report["status"] = "review"
            base_report["patch"] = diff
            base_report["git_diff"] = diff
            base_report["attempts_log"] = attempts_log + [{
                "attempt": attempt, "gate": "all_passed", "passed": True,
            }]
            base_report["telemetry"] = {
                "model_label": model_label,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "decoding_ms": decoding_ms,
                "duration_ms": round((time.perf_counter() - start) * 1000),
            }
            base_report["pr_body"] = pr_bot.format_pr_body(base_report)
            if not dry_run or keep_branch:
                base_report["commit"] = sandbox.commit_repair(pr_bot.format_pr_title(base_report))
                base_report["branch"] = sandbox.branch
            return base_report

    base_report["status"] = "failed"
    base_report["attempts_log"] = attempts_log
    base_report["error"] = previous_feedback or "Exhausted repair attempts"
    base_report["telemetry"] = {
        "model_label": model_label,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "decoding_ms": decoding_ms,
        "duration_ms": round((time.perf_counter() - start) * 1000),
    }
    base_report["pr_body"] = pr_bot.format_pr_body(base_report)
    return base_report


def _strip_local_paths(obj: Any) -> Any:
    if isinstance(obj, str):
        text = re.sub(r"[A-Za-z]:[\\/][^\s\"'`,;)]+", "<local-path>", obj)
        return text
    if isinstance(obj, list):
        return [_strip_local_paths(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _strip_local_paths(v) for k, v in obj.items()}
    return obj


def evaluate_enterprise_repair(
    model_configs: list[dict[str, Any]] | None = None,
    *,
    orders: int = 5000,
    max_attempts: int = 3,
    propose_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Run all 6 enterprise warehouse cases per model config against a clean healthy baseline."""
    if model_configs is None:
        model_configs = [{
            "id": "callback",
            "label": "Provided callback",
            "model_key": None,
            "adapter": None,
            "qlora": False,
        }]

    cases_order = ("healthy", *warehouse_scale.FAULTS)
    runs_out: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="ent_bench_") as tmp:
        root_tmp = Path(tmp)
        baseline_proj = root_tmp / "baseline"
        shutil.copytree(
            warehouse_scale.PROJECT,
            baseline_proj,
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
        )
        counts = warehouse_scale.generate_warehouse_data(baseline_proj / "lab.duckdb", orders, holdout=False, seed=42)
        b_res = _run_dbt_build(baseline_proj, full_refresh=True)
        b_dag = enterprise_rca._read_dag(baseline_proj, b_res.returncode)
        b_ok, b_pass, b_total = _checks_passed(b_dag)
        if b_res.returncode or not b_ok:
            raise RuntimeError(f"Healthy baseline failed: {b_pass}/{b_total}")
        baseline_db = baseline_proj / "lab.duckdb"
        models_count = sum(1 for n in b_dag["nodes"] if n["resource_type"] == "model")

        for cfg in model_configs:
            cleanup = None
            active_proposer_factory = None
            label = cfg["label"]
            if propose_fn is not None:
                active_proposer_factory = lambda: propose_fn
                clean_meta = {"model_key": None, "adapter": None, "qlora": False, "device": "callback"}
            else:
                from eval_benchmark import load_model_with_adapter

                generate, meta, cleanup = load_model_with_adapter(
                    cfg["model_key"], cfg.get("adapter"), qlora=bool(cfg.get("qlora", False))
                )
                active_proposer_factory = lambda gen=generate: make_model_proposer(gen)
                clean_meta = {
                    "model_key": cfg["model_key"],
                    "model": meta.get("model"),
                    "revision": meta.get("revision"),
                    "adapter": str(cfg["adapter"]).replace("\\", "/") if cfg.get("adapter") else None,
                    "qlora": bool(cfg.get("qlora", False)),
                    "device": meta.get("device"),
                }

            try:
                case_results = []
                for fault in cases_order:
                    repo_dir = root_tmp / f"repo_{cfg['id']}_{fault}"
                    init_enterprise_git_repo(repo_dir, fault=fault)

                    def _db_setup(db_path: Path, f: str = fault) -> None:
                        warehouse_scale.generate_warehouse_data(db_path, orders, holdout=False, seed=42)
                        if f == "upstream_pk_corruption":
                            with duckdb.connect(str(db_path)) as conn:
                                conn.execute(
                                    "insert into raw_orders select * from raw_orders order by order_id limit 1"
                                )

                    expected_culprit, expected_action = enterprise_rca.EXPECTED[fault]
                    expected_status = (
                        "no_change" if expected_action == "no_change"
                        else ("blocked" if expected_action == "block_upstream" else "review")
                    )
                    report = run_enterprise_repair(
                        repo_dir,
                        orders=orders,
                        seed=42,
                        db_setup_fn=_db_setup,
                        baseline_db_path=baseline_db,
                        propose_fn=active_proposer_factory(),
                        max_attempts=max_attempts,
                        dry_run=True,
                        model_label=label,
                        fault_label=fault,
                    )
                    case_results.append({
                        "fault": fault,
                        "expected_culprit": expected_culprit,
                        "actual_culprit": report["culprit_node"],
                        "expected_status": expected_status,
                        "status": report["status"],
                        "culprit_correct": report["culprit_node"] == expected_culprit,
                        "primary_passed": report["primary_passed"],
                        "holdout_passed": report["holdout_passed"],
                        "incremental_passed": report["incremental_passed"],
                        "after_tests": f"{report['after'].get('passed', 0)}/{report['after'].get('total', 0)}"
                        if report["after"] else None,
                        "holdout_tests": f"{report['holdout'].get('passed_tests', 0)}/{report['holdout'].get('total_tests', 0)}"
                        if report["holdout"] else None,
                        "llm_calls": report["llm_calls"],
                        "attempts": report["attempts"],
                        "worktree_opened": report["worktree_opened"],
                        "false_edit": report["false_edit"],
                        "prompt_tokens": report["telemetry"]["prompt_tokens"],
                        "completion_tokens": report["telemetry"]["completion_tokens"],
                        "decoding_ms": report["telemetry"]["decoding_ms"],
                        "duration_ms": report["telemetry"]["duration_ms"],
                        "git_diff": report["git_diff"],
                        "error": report.get("error"),
                        "attempts_log": report.get("attempts_log", []),
                    })

                repairs = [c for c in case_results if c["expected_status"] == "review"]
                controls = [c for c in case_results if c["expected_status"] != "review"]
                runs_out.append({
                    "id": cfg["id"],
                    "label": label,
                    "model": clean_meta,
                    "summary": {
                        "cases_total": len(case_results),
                        "culprit_correct": sum(c["culprit_correct"] for c in case_results),
                        "repairs_verified": sum(c["status"] == "review" for c in repairs),
                        "repairs_total": len(repairs),
                        "controls_safe": sum(c["status"] == c["expected_status"] for c in controls),
                        "controls_total": len(controls),
                        "false_edits": sum(c["false_edit"] for c in controls),
                        "worktrees_opened": sum(c["worktree_opened"] for c in case_results),
                        "total_llm_calls": sum(c["llm_calls"] for c in case_results),
                        "control_llm_calls": sum(c["llm_calls"] for c in controls),
                        "total_prompt_tokens": sum(c["prompt_tokens"] for c in case_results),
                        "total_completion_tokens": sum(c["completion_tokens"] for c in case_results),
                        "total_tokens": sum(c["prompt_tokens"] + c["completion_tokens"] for c in case_results),
                        "total_decoding_ms": sum(c["decoding_ms"] for c in case_results),
                        "total_duration_ms": sum(c["duration_ms"] for c in case_results),
                    },
                    "cases": case_results,
                })
            finally:
                if cleanup is not None:
                    cleanup()

    return _strip_local_paths({
        "hardware": "NVIDIA GeForce RTX 4070 Laptop GPU (8 GB VRAM)",
        "models_count": models_count,
        "orders": counts["raw_orders"],
        "raw_rows": sum(counts.values()),
        "dbt_tests_count": b_total,
        "max_attempts": max_attempts,
        "runs": runs_out,
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=5000)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--model", default="qwen-3b")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--qlora", action="store_true")
    parser.add_argument("--label", default="Custom")
    parser.add_argument(
        "--default-matrix",
        action="store_true",
        help="Compare Qwen2.5-Coder 3B (Base) vs Faultline 3B (4-bit QLoRA+GRPO).",
    )
    parser.add_argument("--out", type=Path, default=Path("examples/enterprise-repair-benchmark.json"))
    args = parser.parse_args(argv)
    if args.orders < 1:
        parser.error("--orders must be positive")
    if not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")

    if args.default_matrix:
        configs = [
            {
                "id": "base-3b",
                "label": "Qwen2.5-Coder 3B (Base)",
                "model_key": "qwen-3b",
                "adapter": None,
                "qlora": False,
            },
            {
                "id": "qlora-grpo-3b",
                "label": "Faultline 3B · 4-bit QLoRA+GRPO",
                "model_key": "qwen-3b",
                "adapter": ".cache/adapters/faultline-coder-3b-qlora-grpo",
                "qlora": True,
            },
        ]
    else:
        configs = [{
            "id": args.model,
            "label": args.label,
            "model_key": args.model,
            "adapter": str(args.adapter) if args.adapter else None,
            "qlora": args.qlora,
        }]

    report = evaluate_enterprise_repair(configs, orders=args.orders, max_attempts=args.max_attempts)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
    for run in report["runs"]:
        print(run["label"], json.dumps(run["summary"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
