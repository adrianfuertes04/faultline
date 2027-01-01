"""AST-based dbt regression contract synthesis with 3-gate mutation verification."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

import sqlglot
from sqlglot import exp

from faultline.evaluation import warehouse_scale

_REF_RE = re.compile(r"\{\{\s*ref\(\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1\s*\)\s*\}\}")
_CONFIG_RE = re.compile(r"^\s*\{\{\s*config\(([^}]*)\)\s*\}\}\s*", re.S)
_UNIQUE_KEY_RE = re.compile(r"\bunique_key\s*=\s*(['\"])([A-Za-z_][A-Za-z0-9_]*)\1")
_INCREMENTAL_RE = re.compile(
    r"\{%\s*if\s+is_incremental\(\)\s*%\}.*?\{%\s*endif\s*%\}\s*$", re.S
)
_SAFE_DIVIDE_RE = re.compile(
    r"\{\{\s*safe_divide\(\s*(['\"])(.*?)\1\s*,\s*(['\"])(.*?)\3\s*\)\s*\}\}", re.S
)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ALLOWED_CONTRACT_NODES = frozenset(
    """select from table identifier column alias group where distinct star
    count sum avg min max coalesce nullif join eq neq gt gte lt lte and or is not null
    literal tablealias subquery paren cast trycast datatype with cte having like ilike
    between union except tuple concat lower upper round extract datepart
    nullsafeneq nullsafeeq filter case if mul div add sub neg in interval var boolean
    abs""".split()
)

_FORBIDDEN_FUNCTIONS = frozenset(
    {
        "glob",
        "getenv",
        "current_setting",
        "system",
        "eval",
        "exec",
        "execute",
        "load",
        "install",
        "attach",
        "detach",
        "copy",
        "query",
        "query_table",
        "sniff_csv",
        "st_read",
        "iceberg_scan",
        "delta_scan",
        "excel_scan",
        "mysql_scan",
        "postgres_scan",
        "sqlite_scan",
        "current_user",
        "session_user",
        "export_parquet",
    }
)
_FORBIDDEN_PREFIXES = ("read_", "pragma_", "duckdb_", "sqlite_", "http_", "pg_")
_FLOAT_TYPE_KEYWORDS = ("FLOAT", "DOUBLE", "REAL", "DECIMAL", "NUMERIC")
_REF_SENTINEL_PREFIX = "__faultline_ref_"


def _replace_refs_with_sentinels(sql: str) -> tuple[str, dict[str, str]]:
    """Replace {{ ref('model') }} tokens with unique AST-safe table placeholders."""
    ref_map: dict[str, str] = {}
    name_to_sentinel: dict[str, str] = {}
    prefix = _REF_SENTINEL_PREFIX
    while prefix in sql.lower():
        prefix += "x"

    def _sub(match: re.Match[str]) -> str:
        ref_name = match.group(2).lower()
        if ref_name not in name_to_sentinel:
            sentinel = f"{prefix}{len(name_to_sentinel)}__"
            name_to_sentinel[ref_name] = sentinel
            ref_map[sentinel] = ref_name
        return name_to_sentinel[ref_name]

    plain_sql = _REF_RE.sub(_sub, sql)
    return plain_sql, ref_map


def _restore_refs_in_tree(tree: exp.Expression, ref_map: dict[str, str]) -> exp.Expression:
    """Return a clone of tree with placeholder table identifiers restored to {{ ref(...) }}."""
    cloned = tree.copy()
    for tbl in cloned.find_all(exp.Table):
        key = tbl.name.lower()
        if key in ref_map:
            ref_name = ref_map[key]
            tbl.set("this", exp.Identifier(this=f"{{{{ ref('{ref_name}') }}}}", quoted=False))
    return cloned


def _is_forbidden_function_name(name: str) -> bool:
    low = name.lower()
    return low in _FORBIDDEN_FUNCTIONS or low.startswith(_FORBIDDEN_PREFIXES)


def validate_contract_sql(sql: str) -> str:
    """Validate a read-only single-SELECT dbt contract test SQL via SQLGlot allowlist."""
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("Contract SQL must be a non-empty string")
    cleaned = sql.strip()
    if len(cleaned) > 8000:
        raise ValueError("Contract SQL exceeds 8000 characters")
    if ";" in cleaned:
        raise ValueError("Semicolons and multi-statement SQL are not allowed")

    plain_sql, ref_map = _replace_refs_with_sentinels(cleaned)
    if "{" in plain_sql or "}" in plain_sql:
        raise ValueError("Non-ref Jinja expressions are not allowed in contract SQL")

    try:
        statements = sqlglot.parse(plain_sql, read="duckdb")
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(f"Invalid DuckDB SQL: {exc}") from exc
    if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union, exp.Except)):
        raise ValueError("Contract SQL must be a single read-only SELECT statement")

    tree = statements[0]
    for node in tree.walk():
        if isinstance(node, exp.Func):
            fn_name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if _is_forbidden_function_name(fn_name):
                raise ValueError(f"Disallowed SQL function: {fn_name}")
            if isinstance(node, exp.Anonymous):
                raise ValueError(f"Disallowed anonymous SQL function: {fn_name}")
        if node.key not in _ALLOWED_CONTRACT_NODES:
            raise ValueError(f"Disallowed SQL construct: {node.key}")
        node.comments = None

    cte_names = {cte.alias.lower() for cte in tree.find_all(exp.CTE) if cte.alias}
    tables = list(tree.find_all(exp.Table))
    if not tables:
        raise ValueError("Contract SQL must reference at least one dbt ref()")
    referenced_ref = False
    for tbl in tables:
        tname = tbl.name.lower()
        if len(tbl.parts) != 1:
            raise ValueError(f"Qualified table references are not allowed: {tbl.sql(dialect='duckdb')}")
        if tname in ref_map:
            referenced_ref = True
        elif tname not in cte_names:
            raise ValueError(f"Only CTEs or dbt ref() targets are allowed, got: {tbl.name}")
    if not referenced_ref:
        raise ValueError("Contract SQL must reference at least one dbt ref()")

    restored = _restore_refs_in_tree(tree, ref_map)
    rendered = restored.sql(dialect="duckdb", pretty=True)
    if ";" in rendered:
        raise ValueError("Unexpected semicolon in rendered contract SQL")
    stripped_rendered = _REF_RE.sub("", rendered)
    if "{" in stripped_rendered or "}" in stripped_rendered:
        raise ValueError("Unexpected Jinja token in rendered contract SQL")
    return rendered


def _strip_model_envelope(source_sql: str) -> tuple[str, str | None]:
    """Strip dbt config/incremental blocks and expand safe_divide for AST diffing."""
    body = source_sql or ""
    unique_key: str | None = None
    cfg_match = _CONFIG_RE.match(body)
    if cfg_match:
        uk_match = _UNIQUE_KEY_RE.search(cfg_match.group(1))
        if uk_match:
            unique_key = uk_match.group(2)
        body = body[cfg_match.end():]
    body = _INCREMENTAL_RE.sub("", body).strip()
    body = _SAFE_DIVIDE_RE.sub(
        lambda m: f"(({m.group(2)}) / nullif(({m.group(4)}), 0))", body
    )
    return body.strip(), unique_key


def _parse_model_select(
    sql: str,
    *,
    allowed_refs: set[str] | None = None,
) -> tuple[exp.Select, dict[str, str], str | None]:
    body, unique_key = _strip_model_envelope(sql)
    plain_sql, ref_map = _replace_refs_with_sentinels(body)
    if "{" in plain_sql or "}" in plain_sql:
        raise ValueError("Unsupported Jinja syntax remaining after envelope stripping")
    tree = sqlglot.parse_one(plain_sql, read="duckdb")
    if not isinstance(tree, exp.Select):
        raise ValueError("Model SQL must be a SELECT statement")
    if allowed_refs is not None:
        unexpected = sorted(set(ref_map.values()) - allowed_refs)
        if unexpected:
            raise ValueError(f"Model references undeclared upstream_refs: {unexpected}")
    return tree, ref_map, unique_key


def _strip_parens(node: exp.Expression) -> exp.Expression:
    cur = node
    while isinstance(cur, exp.Paren):
        cur = cur.this
    return cur


def _normalize_sql(node: exp.Expression | None) -> str:
    if node is None:
        return ""
    clone = _strip_parens(node).copy()
    for sub in clone.walk():
        sub.comments = None
    return clone.sql(dialect="duckdb").lower().strip()


def _split_and_conjuncts(expr: exp.Expression | None) -> dict[str, exp.Expression]:
    if expr is None:
        return {}
    unwrapped = _strip_parens(expr)
    if isinstance(unwrapped, exp.And):
        left = _split_and_conjuncts(unwrapped.left)
        right = _split_and_conjuncts(unwrapped.right)
        return {**left, **right}
    return {_normalize_sql(unwrapped): unwrapped}


def _extract_projections(tree: exp.Select) -> dict[str, tuple[str, exp.Expression]]:
    projections: dict[str, tuple[str, exp.Expression]] = {}
    for proj in tree.expressions:
        if isinstance(proj, exp.Star):
            projections["*"] = ("*", proj)
            continue
        if isinstance(proj, exp.Alias):
            out_name = proj.alias
            inner = proj.this
        else:
            out_name = proj.alias_or_name
            inner = proj
        if out_name:
            projections[out_name.lower()] = (out_name, inner)
    return projections


def _projection_name_for_expr(
    expr: exp.Expression,
    projections: dict[str, tuple[str, exp.Expression]],
) -> str:
    target = _normalize_sql(expr)
    for out_name, inner in projections.values():
        if _normalize_sql(inner) == target:
            return out_name
    if isinstance(expr, exp.Column):
        return expr.name
    raise ValueError(f"Could not map GROUP BY expression to output column: {expr.sql(dialect='duckdb')}")


def _has_approx_numeric(expr: exp.Expression) -> bool:
    for node in expr.walk():
        if isinstance(node, (exp.Div, exp.Avg)):
            return True
        if isinstance(node, exp.Cast):
            to_sql = node.to.sql(dialect="duckdb").upper()
            if any(tok in to_sql for tok in _FLOAT_TYPE_KEYWORDS):
                return True
    return False


def _unwrap_additive_agg(expr: exp.Expression) -> exp.Expression | None:
    target = _strip_parens(expr)
    if isinstance(target, exp.Filter):
        target = _strip_parens(target.this)
    if isinstance(target, exp.Sum):
        return target
    if isinstance(target, exp.Count) and not isinstance(target.this, exp.Distinct):
        return target
    return None


def _contains_agg(expr: exp.Expression) -> bool:
    return any(isinstance(node, exp.AggFunc) for node in expr.walk())


def _select_clauses_sql(
    tree: exp.Select,
    ref_map: dict[str, str],
    *,
    include_group: bool = False,
) -> str:
    """Render FROM / JOIN / WHERE (and optional GROUP BY / HAVING) with {{ ref(...) }}."""
    parts: list[str] = []
    from_node = tree.args.get("from_") or tree.args.get("from")
    if from_node is not None:
        parts.append(_restore_refs_in_tree(from_node, ref_map).sql(dialect="duckdb"))
    for join in tree.args.get("joins") or []:
        parts.append(_restore_refs_in_tree(join, ref_map).sql(dialect="duckdb"))
    where_node = tree.args.get("where")
    if where_node is not None:
        parts.append(_restore_refs_in_tree(where_node, ref_map).sql(dialect="duckdb"))
    if include_group:
        group_node = tree.args.get("group")
        if group_node is not None:
            parts.append(_restore_refs_in_tree(group_node, ref_map).sql(dialect="duckdb"))
        having_node = tree.args.get("having")
        if having_node is not None:
            parts.append(_restore_refs_in_tree(having_node, ref_map).sql(dialect="duckdb"))
    return "\n".join(parts)


def _comparison_predicate(
    left_sql: str,
    right_sql: str,
    *,
    approx: bool,
    tolerance: str = "1e-9",
) -> str:
    if approx:
        return (
            f"({left_sql} is null) <> ({right_sql} is null)"
            f" or abs({left_sql} - {right_sql}) > {tolerance}"
        )
    return f"{left_sql} is distinct from {right_sql}"


def _pick_join_key(
    fixed_projs: dict[str, tuple[str, exp.Expression]],
    broken_projs: dict[str, tuple[str, exp.Expression]],
    changed_keys: set[str],
    *,
    preferred: str | None = None,
) -> str:
    candidates = [
        k for k in fixed_projs
        if k != "*" and k in broken_projs and k not in changed_keys
    ]
    if preferred is not None:
        pref_low = preferred.lower()
        if pref_low in fixed_projs and pref_low in broken_projs and pref_low not in changed_keys:
            return fixed_projs[pref_low][0]
        if pref_low in fixed_projs and pref_low in broken_projs:
            return fixed_projs[pref_low][0]
        raise ValueError(f"Requested key_column {preferred!r} is not projected by both models")
    for k in candidates:
        if k == "id" or k.endswith("_id"):
            return fixed_projs[k][0]
    if candidates:
        return fixed_projs[candidates[0]][0]
    raise ValueError("Could not infer a stable key column for reconciliation contract")


def _synthesize_join_removed(
    model_name: str,
    fixed: exp.Select,
    fixed_ref_map: dict[str, str],
    fixed_projs: dict[str, tuple[str, exp.Expression]],
    removed_refs: list[str],
    key_column: str | None,
    unique_key: str | None,
) -> tuple[str, str]:
    group_node = fixed.args.get("group")
    removed_label = ", ".join(removed_refs) if removed_refs else "redundant join"
    if group_node is not None and group_node.expressions:
        group_exprs = list(group_node.expressions)
        key_pairs = [
            (_restore_refs_in_tree(expr, fixed_ref_map).sql(dialect="duckdb"),
             _projection_name_for_expr(expr, fixed_projs))
            for expr in group_exprs
        ]
        if key_column is not None and key_column.lower() not in {p[1].lower() for p in key_pairs}:
            raise ValueError(f"Requested key_column {key_column!r} is not in GROUP BY grain")
        additive_cols: list[tuple[str, str, bool]] = []
        for out_name, inner in fixed_projs.values():
            if out_name == "*" or _unwrap_additive_agg(inner) is None:
                continue
            rendered_expr = _restore_refs_in_tree(inner, fixed_ref_map).sql(dialect="duckdb")
            additive_cols.append((out_name, rendered_expr, _has_approx_numeric(inner)))

        exp_select = [f"{expr_sql} as _k{idx}" for idx, (expr_sql, _) in enumerate(key_pairs)]
        act_select = [f"{out_name} as _k{idx}" for idx, (_, out_name) in enumerate(key_pairs)]
        act_select.append("count(*) as actual_rows")
        checks = ["a.actual_rows is distinct from 1"]
        for out_name, expr_sql, is_approx in additive_cols:
            exp_select.append(f"{expr_sql} as exp_{out_name}")
            act_select.append(f"sum({out_name}) as act_{out_name}")
            checks.append(
                _comparison_predicate(f"e.exp_{out_name}", f"a.act_{out_name}", approx=is_approx)
            )
        clauses = _select_clauses_sql(fixed, fixed_ref_map, include_group=True)
        join_on = " and ".join(f"e._k{idx} = a._k{idx}" for idx in range(len(key_pairs)))
        out_keys = ", ".join(
            f"coalesce(e._k{idx}, a._k{idx}) as {out_name}"
            for idx, (_, out_name) in enumerate(key_pairs)
        )
        act_group = ", ".join(out_name for _, out_name in key_pairs)
        sql = (
            f"with expected as (\n"
            f"    select {', '.join(exp_select)}\n"
            f"    {clauses}\n"
            f"),\n"
            f"actual as (\n"
            f"    select {', '.join(act_select)}\n"
            f"    from {{{{ ref('{model_name}') }}}}\n"
            f"    group by {act_group}\n"
            f")\n"
            f"select {out_keys}\n"
            f"from expected e\n"
            f"full outer join actual a on {join_on}\n"
            f"where {' or '.join(checks)}"
        )
        key_label = ", ".join(name for _, name in key_pairs)
        desc = (
            f"Join removed ({removed_label}) in {model_name}; enforces grain uniqueness and "
            f"additive aggregate conservation on ({key_label})."
        )
        return sql, desc

    # Ungrouped join removal: enforce uniqueness on the model grain key.
    grain_key = key_column or unique_key
    if grain_key is None:
        for k, (out_name, _) in fixed_projs.items():
            if k == "id" or k.endswith("_id"):
                grain_key = out_name
                break
    if grain_key is None:
        first_col = next((out for k, (out, _) in fixed_projs.items() if k != "*"), None)
        grain_key = first_col
    if grain_key is None:
        raise ValueError("Cannot determine grain key column for ungrouped join-removal contract")
    sql = (
        f"select {grain_key}, count(*) as row_count\n"
        f"from {{{{ ref('{model_name}') }}}}\n"
        f"group by {grain_key}\n"
        f"having count(*) > 1"
    )
    desc = (
        f"Join removed ({removed_label}) in {model_name}; enforces row grain uniqueness "
        f"on {grain_key}."
    )
    return sql, desc


def _synthesize_predicate_restored(
    model_name: str,
    fixed: exp.Select,
    fixed_ref_map: dict[str, str],
    fixed_projs: dict[str, tuple[str, exp.Expression]],
    added_preds: list[exp.Expression],
) -> tuple[str, str]:
    fixed_sql = _restore_refs_in_tree(fixed, fixed_ref_map).sql(dialect="duckdb")
    if "*" in fixed_projs:
        act_cols = "*"
    else:
        act_cols = ", ".join(out_name for out_name, _ in fixed_projs.values())
    sql = (
        f"with expected as (\n"
        f"    {fixed_sql}\n"
        f"),\n"
        f"actual as (\n"
        f"    select {act_cols}\n"
        f"    from {{{{ ref('{model_name}') }}}}\n"
        f"),\n"
        f"extra_rows as (\n"
        f"    select * from actual\n"
        f"    except all\n"
        f"    select * from expected\n"
        f"),\n"
        f"missing_rows as (\n"
        f"    select * from expected\n"
        f"    except all\n"
        f"    select * from actual\n"
        f")\n"
        f"select * from extra_rows\n"
        f"union all\n"
        f"select * from missing_rows"
    )
    pred_summary = " and ".join(
        _restore_refs_in_tree(p, fixed_ref_map).sql(dialect="duckdb") for p in added_preds
    )
    desc = (
        f"WHERE predicate restored ({pred_summary}) in {model_name}; verifies exact "
        f"bidirectional rowset parity against the filtered upstream source."
    )
    return sql, desc


def _synthesize_reconciliation(
    model_name: str,
    fixed: exp.Select,
    fixed_ref_map: dict[str, str],
    fixed_projs: dict[str, tuple[str, exp.Expression]],
    broken_projs: dict[str, tuple[str, exp.Expression]],
    changed_cols: list[tuple[str, exp.Expression, exp.Expression]],
    *,
    is_aggregate: bool,
    key_column: str | None,
    unique_key: str | None,
) -> tuple[str, str]:
    changed_keys = {name.lower() for name, _, _ in changed_cols}
    group_node = fixed.args.get("group")
    if is_aggregate and group_node is not None and group_node.expressions:
        key_pairs = [
            (_restore_refs_in_tree(expr, fixed_ref_map).sql(dialect="duckdb"),
             _projection_name_for_expr(expr, fixed_projs))
            for expr in group_node.expressions
        ]
    elif is_aggregate:
        key_pairs = []
    else:
        join_key = _pick_join_key(
            fixed_projs,
            broken_projs,
            changed_keys,
            preferred=key_column or unique_key,
        )
        key_fixed_expr = _restore_refs_in_tree(
            fixed_projs[join_key.lower()][1], fixed_ref_map
        ).sql(dialect="duckdb")
        key_pairs = [(key_fixed_expr, join_key)]

    exp_select = [f"{expr_sql} as _k{idx}" for idx, (expr_sql, _) in enumerate(key_pairs)]
    act_select = [f"{out_name} as _k{idx}" for idx, (_, out_name) in enumerate(key_pairs)]
    checks: list[str] = []
    select_out: list[str] = [
        f"coalesce(e._k{idx}, a._k{idx}) as {out_name}"
        for idx, (_, out_name) in enumerate(key_pairs)
    ]

    for out_name, _, f_expr in changed_cols:
        rendered_expr = _restore_refs_in_tree(f_expr, fixed_ref_map).sql(dialect="duckdb")
        exp_select.append(f"{rendered_expr} as exp_{out_name}")
        act_select.append(f"{out_name} as act_{out_name}")
        select_out.extend([f"e.exp_{out_name}", f"a.act_{out_name}"])
        checks.append(
            _comparison_predicate(
                f"e.exp_{out_name}",
                f"a.act_{out_name}",
                approx=_has_approx_numeric(f_expr),
            )
        )

    clauses = _select_clauses_sql(fixed, fixed_ref_map, include_group=is_aggregate)
    if key_pairs:
        join_sql = (
            "full outer join actual a on "
            + " and ".join(f"e._k{idx} = a._k{idx}" for idx in range(len(key_pairs)))
        )
    else:
        join_sql = "cross join actual a"

    sql = (
        f"with expected as (\n"
        f"    select {', '.join(exp_select)}\n"
        f"    {clauses}\n"
        f"),\n"
        f"actual as (\n"
        f"    select {', '.join(act_select)}\n"
        f"    from {{{{ ref('{model_name}') }}}}\n"
        f")\n"
        f"select {', '.join(select_out)}\n"
        f"from expected e\n"
        f"{join_sql}\n"
        f"where {' or '.join(checks)}"
    )
    cols_label = ", ".join(name for name, _, _ in changed_cols)
    kind = "Aggregate expression" if is_aggregate else "Column expression"
    desc = (
        f"{kind} changed ({cols_label}) in {model_name}; reconciles model output "
        f"against upstream invariant."
    )
    return sql, desc


def synthesize_regression_test(
    broken_sql: str,
    fixed_sql: str,
    model_name: str,
    *,
    key_column: str | None = None,
    upstream_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Synthesize a validated dbt singular regression test from an AST diff."""
    if not isinstance(model_name, str) or not _IDENT_RE.fullmatch(model_name):
        raise ValueError(f"Invalid model_name: {model_name!r}")
    if key_column is not None and not _IDENT_RE.fullmatch(key_column):
        raise ValueError(f"Invalid key_column: {key_column!r}")

    allowed_refs = {r.lower() for r in upstream_refs} if upstream_refs is not None else None
    broken, broken_ref_map, broken_uk = _parse_model_select(broken_sql, allowed_refs=allowed_refs)
    fixed, fixed_ref_map, fixed_uk = _parse_model_select(fixed_sql, allowed_refs=allowed_refs)
    unique_key = fixed_uk or broken_uk

    broken_joins = list(broken.args.get("joins") or [])
    fixed_joins = list(fixed.args.get("joins") or [])
    broken_join_refs = {
        broken_ref_map[j.this.name.lower()]
        for j in broken_joins
        if isinstance(j.this, exp.Table) and j.this.name.lower() in broken_ref_map
    }
    fixed_join_refs = {
        fixed_ref_map[j.this.name.lower()]
        for j in fixed_joins
        if isinstance(j.this, exp.Table) and j.this.name.lower() in fixed_ref_map
    }
    removed_refs = sorted(broken_join_refs - fixed_join_refs)

    broken_where = broken.args.get("where")
    fixed_where = fixed.args.get("where")
    broken_preds = _split_and_conjuncts(broken_where.this if broken_where else None)
    fixed_preds = _split_and_conjuncts(fixed_where.this if fixed_where else None)
    added_preds = [expr for norm, expr in fixed_preds.items() if norm not in broken_preds]

    broken_projs = _extract_projections(broken)
    fixed_projs = _extract_projections(fixed)
    changed_cols = [
        (out_name, broken_projs[k][1], f_expr)
        for k, (out_name, f_expr) in fixed_projs.items()
        if k != "*" and k in broken_projs and _normalize_sql(broken_projs[k][1]) != _normalize_sql(f_expr)
    ]

    if removed_refs or len(broken_joins) > len(fixed_joins):
        pattern = "join_removed_grain_preserved"
        raw_sql, description = _synthesize_join_removed(
            model_name, fixed, fixed_ref_map, fixed_projs, removed_refs, key_column, unique_key
        )
    elif added_preds:
        pattern = "predicate_restored"
        raw_sql, description = _synthesize_predicate_restored(
            model_name, fixed, fixed_ref_map, fixed_projs, added_preds
        )
    elif changed_cols:
        is_agg = (
            fixed.args.get("group") is not None
            or any(_contains_agg(b) or _contains_agg(f) for _, b, f in changed_cols)
        )
        pattern = "aggregation_changed" if is_agg else "expression_changed"
        raw_sql, description = _synthesize_reconciliation(
            model_name,
            fixed,
            fixed_ref_map,
            fixed_projs,
            broken_projs,
            changed_cols,
            is_aggregate=is_agg,
            key_column=key_column,
            unique_key=unique_key,
        )
    else:
        raise ValueError("No structural repair pattern detected between broken_sql and fixed_sql")

    validated_sql = validate_contract_sql(raw_sql)
    test_name = f"contract_{model_name}_{pattern}"
    return {
        "test_name": test_name,
        "model_name": model_name,
        "pattern": pattern,
        "description": description,
        "sql": validated_sql,
        "validated": True,
    }


def evaluate_mutation_gates(
    broken_failures: int,
    fixed_failures: int,
    holdout_failures: int,
    *,
    broken_status: str = "fail",
    fixed_status: str = "pass",
    holdout_status: str = "pass",
) -> dict[str, Any]:
    """Classify the 3-gate mutation verification outcome and reject vacuous or flaky tests."""
    broken_caught = broken_status == "fail" and broken_failures > 0
    fixed_passed = fixed_status == "pass" and fixed_failures == 0
    holdout_passed = holdout_status == "pass" and holdout_failures == 0
    vacuous = broken_failures == 0
    flaky = fixed_failures > 0 or holdout_failures > 0

    if not broken_caught:
        rejection_reason = "vacuous_contract" if vacuous else "broken_gate_unexpected_status"
    elif not fixed_passed:
        rejection_reason = "flaky_on_primary"
    elif not holdout_passed:
        rejection_reason = "flaky_on_holdout"
    else:
        rejection_reason = None

    return {
        "broken_failures": int(broken_failures),
        "broken_status": broken_status,
        "broken_caught": broken_caught,
        "fixed_failures": int(fixed_failures),
        "fixed_status": fixed_status,
        "fixed_passed": fixed_passed,
        "holdout_failures": int(holdout_failures),
        "holdout_status": holdout_status,
        "holdout_passed": holdout_passed,
        "vacuous": vacuous,
        "flaky": flaky,
        "rejection_reason": rejection_reason,
        "mutation_verified": broken_caught and fixed_passed and holdout_passed,
    }


def _run_dbt_gate(
    model_name: str,
    test_name: str,
    test_sql: str,
    *,
    orders: int,
    holdout: bool,
    fault: str | None = None,
    seed: int = 42,
    timeout: int = 180,
) -> dict[str, Any]:
    start = time.perf_counter()
    env = {**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
    with tempfile.TemporaryDirectory(prefix="contract_gate_") as tmp:
        project = shutil.copytree(
            warehouse_scale.PROJECT,
            Path(tmp) / "project",
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
        )
        warehouse_scale.generate_warehouse_data(
            project / "lab.duckdb", orders, holdout=holdout, seed=seed
        )
        if fault is not None:
            warehouse_scale.inject_fault(project, fault)
        test_path = project / "tests" / f"{test_name}.sql"
        test_path.write_text(test_sql + "\n", encoding="utf-8", newline="\n")

        run_proc = subprocess.run(
            ["dbt", "run", "--select", f"+{model_name}", "--profiles-dir", ".", "--quiet", "--full-refresh"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if run_proc.returncode != 0:
            raise RuntimeError(
                f"dbt run failed for {model_name} (holdout={holdout}, fault={fault}): exit {run_proc.returncode}"
            )

        test_proc = subprocess.run(
            ["dbt", "test", "--select", test_name, "--profiles-dir", ".", "--quiet"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        results_path = project / "target" / "run_results.json"
        if not results_path.is_file():
            raise RuntimeError(
                f"dbt test produced no run_results.json for {test_name} (exit {test_proc.returncode})"
            )
        results = json.loads(results_path.read_text(encoding="utf-8")).get("results") or []
        matching = [
            r for r in results
            if r.get("unique_id", "").endswith(f".{test_name}")
            or f".{test_name}." in r.get("unique_id", "")
        ]
        if len(matching) != 1:
            raise RuntimeError(f"Expected 1 dbt test result for {test_name}, got {len(matching)}")
        res = matching[0]
        status = str(res.get("status") or "")
        if status == "error":
            raise RuntimeError(f"dbt test errored for {test_name}")
        failures = int(res.get("failures") or 0)
        return {
            "status": status,
            "failures": failures,
            "returncode": test_proc.returncode,
            "elapsed_ms": round((time.perf_counter() - start) * 1000),
        }


def verify_contract_mutation(
    fault: str,
    *,
    orders: int = 2000,
    seed: int = 42,
    contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize a contract for an enterprise SQL fault and verify all 3 dbt mutation gates."""
    if fault not in warehouse_scale._SQL_FAULTS:
        raise ValueError(f"Unsupported SQL fault: {fault!r}")
    if not shutil.which("dbt"):
        raise RuntimeError("dbt CLI required on PATH")

    relative, _, _ = warehouse_scale._SQL_FAULTS[fault]
    fixed_path = warehouse_scale.PROJECT / "models" / relative
    model_name = fixed_path.stem
    fixed_sql = fixed_path.read_text(encoding="utf-8")

    if contract is None:
        with tempfile.TemporaryDirectory(prefix="contract_diff_") as tmp:
            project = shutil.copytree(
                warehouse_scale.PROJECT,
                Path(tmp) / "project",
                ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
            )
            warehouse_scale.inject_fault(project, fault)
            broken_sql = (project / "models" / relative).read_text(encoding="utf-8")
        contract = synthesize_regression_test(broken_sql, fixed_sql, model_name)
    else:
        validated_sql = validate_contract_sql(contract["sql"])
        contract = {**contract, "sql": validated_sql, "validated": True}

    test_name = str(contract["test_name"])
    if not _IDENT_RE.fullmatch(test_name):
        raise ValueError(f"Invalid test_name: {test_name!r}")

    broken_gate = _run_dbt_gate(
        model_name, test_name, contract["sql"], orders=orders, holdout=False, fault=fault, seed=seed
    )
    fixed_gate = _run_dbt_gate(
        model_name, test_name, contract["sql"], orders=orders, holdout=False, fault=None, seed=seed
    )
    holdout_gate = _run_dbt_gate(
        model_name, test_name, contract["sql"], orders=orders, holdout=True, fault=None, seed=seed
    )

    verdict = evaluate_mutation_gates(
        broken_gate["failures"],
        fixed_gate["failures"],
        holdout_gate["failures"],
        broken_status=broken_gate["status"],
        fixed_status=fixed_gate["status"],
        holdout_status=holdout_gate["status"],
    )
    return {
        "fault": fault,
        "model_name": model_name,
        "test_name": test_name,
        "pattern": contract["pattern"],
        "description": contract["description"],
        "validated": bool(contract["validated"]),
        "sql": contract["sql"],
        **verdict,
        "elapsed_ms": broken_gate["elapsed_ms"] + fixed_gate["elapsed_ms"] + holdout_gate["elapsed_ms"],
    }


def evaluate_contract_synthesis(orders: int = 2000) -> dict[str, Any]:
    """Run mutation-verified regression contract synthesis across all 4 enterprise SQL faults."""
    contracts = [
        verify_contract_mutation(fault, orders=orders)
        for fault in warehouse_scale._SQL_FAULTS
    ]
    total = len(contracts)
    verified = sum(1 for c in contracts if c["mutation_verified"])
    return {
        "total_faults": total,
        "synthesized_count": total,
        "mutation_verified_count": verified,
        "verification_rate": round(verified / total, 4) if total else 0.0,
        "orders": orders,
        "holdout_enabled": True,
        "contracts": contracts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=2000)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.orders < 1:
        parser.error("--orders must be positive")
    if not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")
    report = evaluate_contract_synthesis(orders=args.orders)
    output = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output, encoding="utf-8", newline="\n")
    else:
        print(output, end="")
    return 0 if report["mutation_verified_count"] == report["total_faults"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
