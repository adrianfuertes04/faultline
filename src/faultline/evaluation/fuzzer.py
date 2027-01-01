"""Property-based adversarial holdout fuzzer for Faultline SQL scenarios.

Synthesizes deterministic, schema-derived adversarial datasets that stress edge
cases missed by static benchmark holdouts, without modifying benchmark_suite.py
or reading private holdout_seeds.
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path
import re
from typing import Any

import duckdb
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from faultline.evaluation import benchmark_suite as suite


ADVERSARIAL_CLASSES: tuple[str, ...] = (
    "unmatched_left_join",
    "zero_denominator",
    "null_propagation",
    "retry_duplicates",
    "utc_boundary_shift",
)

_CLOCK_NAME_HINTS = (
    "batch_no",
    "revision",
    "version",
    "seq",
    "sequence",
    "epoch",
    "updated_at",
    "created_at",
    "posted_at",
    "event_at",
    "occurred_at",
    "posted_on",
)
_NUMERIC_TYPES = (int, float, Decimal)
_TOLERANCE = Decimal("0.000001")
_TS_FMT = "%Y-%m-%d %H:%M:%S"
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _parse_csv(content: str) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(content)))
    if not rows:
        return [], []
    return rows[0], rows[1:]


def _format_csv(header: list[str], rows: list[list[str]]) -> str:
    stream = io.StringIO()
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return stream.getvalue()


def _parse_date(value: str) -> date:
    return date.fromisoformat(value[:10])


def _parse_timestamp(value: str) -> datetime:
    text = value.strip()
    if "." in text:
        return datetime.fromisoformat(text)
    return datetime.strptime(text, _TS_FMT)


def _table_schemas(scenario: suite.Scenario) -> dict[str, dict[str, str]]:
    """Infer column types from public scenario.seeds only (never holdout_seeds)."""
    return {table: suite._schema(content) for table, content in scenario.seeds.items()}


def _table_data(scenario: suite.Scenario) -> dict[str, tuple[list[str], list[list[str]]]]:
    return {table: _parse_csv(content) for table, content in scenario.seeds.items()}


def _constraints(scenario: suite.Scenario) -> dict[str, Any]:
    """Collect column-level unique/not_null/relationship constraints."""
    unique: dict[str, set[str]] = {t: set() for t in scenario.seeds}
    not_null: dict[str, set[str]] = {t: set() for t in scenario.seeds}
    fk_map: dict[tuple[str, str], tuple[str, str]] = {}
    referenced_by: dict[tuple[str, str], list[tuple[str, str]]] = {}

    for check in scenario.source_checks:
        table = check["table"]
        col = check["column"]
        kind = check["check"]
        if kind == "unique":
            unique.setdefault(table, set()).add(col)
        elif kind == "not_null":
            not_null.setdefault(table, set()).add(col)
        elif kind == "relationships":
            ref = (check["ref_table"], check["ref_column"])
            fk_map[(table, col)] = ref
            referenced_by.setdefault(ref, []).append((table, col))

    return {
        "unique": unique,
        "not_null": not_null,
        "fk_map": fk_map,
        "referenced_by": referenced_by,
    }


def _next_int(rows: list[list[str]], idx: int, offset: int = 1000) -> int:
    vals = [int(r[idx]) for r in rows if r[idx] != ""]
    return (max(vals) if vals else 0) + offset


def _next_date(rows: list[list[str]], idx: int, days: int = 30) -> date:
    vals = [_parse_date(r[idx]) for r in rows if r[idx] != ""]
    base = max(vals) if vals else date(2025, 1, 1)
    return base + timedelta(days=days)


def _next_timestamp(rows: list[list[str]], idx: int, days: int = 30) -> datetime:
    vals = [_parse_timestamp(r[idx]) for r in rows if r[idx] != ""]
    base = max(vals) if vals else datetime(2025, 1, 1, 12, 0, 0)
    return base + timedelta(days=days)


def _fresh_value(
    col: str,
    kind: str,
    rows: list[list[str]],
    idx: int,
    *,
    tag: str,
    seq: int,
    date_offset: int = 30,
    numeric_value: int | None = None,
) -> str:
    if kind == "bigint":
        if numeric_value is not None:
            return str(numeric_value)
        if col.endswith("_id") or col in ("batch_no", "revision"):
            return str(_next_int(rows, idx, offset=1000 + seq))
        return str(100 + seq * 17)
    if kind == "boolean":
        return "true"
    if kind == "date":
        return _next_date(rows, idx, days=date_offset + seq).isoformat()
    if kind == "timestamp":
        return _next_timestamp(rows, idx, days=date_offset + seq).strftime(_TS_FMT)
    return f"{tag}_{seq}"


def _build_valid_row(
    table: str,
    header: list[str],
    rows: list[list[str]],
    schemas: dict[str, dict[str, str]],
    data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
    *,
    tag: str,
    seq: int,
    overrides: dict[str, str | None] | None = None,
    date_offset: int = 30,
) -> list[str]:
    """Synthesize a row respecting column types and PK/FK constraints."""
    schema = schemas[table]
    overrides = overrides or {}
    row: list[str] = []
    for idx, col in enumerate(header):
        if col in overrides:
            val = overrides[col]
            row.append("" if val is None else str(val))
            continue
        fk = constraints["fk_map"].get((table, col))
        if fk is not None:
            ref_table, ref_col = fk
            ref_header, ref_rows = data[ref_table]
            ref_idx = ref_header.index(ref_col)
            existing = [r[ref_idx] for r in ref_rows if r[ref_idx] != ""]
            row.append(existing[0] if existing else "1")
            continue
        kind = schema[col]
        is_unique = col in constraints["unique"].get(table, set())
        if is_unique and kind == "bigint":
            row.append(str(_next_int(rows, idx, offset=1000 + seq)))
        elif is_unique and kind == "varchar":
            row.append(f"{tag}_key_{seq}")
        else:
            row.append(
                _fresh_value(
                    col,
                    kind,
                    rows,
                    idx,
                    tag=tag,
                    seq=seq,
                    date_offset=date_offset,
                )
            )
    return row


def _resolve_physical_tables(source_name: str, cte_tables: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = [source_name.lower()]
    result: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        if cur in cte_tables:
            stack.extend(cte_tables[cur])
        else:
            result.add(cur)
    return result


def _analyze_sql(scenario: suite.Scenario) -> dict[str, Any]:
    """Extract join structure, division denominators, group keys, and date bounds."""
    tree = suite._validated_tree(scenario, scenario.reference_sql)
    seed_tables = set(scenario.seeds)

    cte_tables: dict[str, set[str]] = {}
    for scope in traverse_scope(tree):
        if scope.is_cte:
            cte_name = scope.expression.parent.alias.lower()
            refs: set[str] = set()
            for rel in scope.tables:
                name = rel.name.lower()
                refs.add(name)
            cte_tables[cte_name] = refs

    left_joins: list[dict[str, Any]] = []
    for scope in traverse_scope(tree):
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        joins = sel.args.get("joins") or []
        from_clause = sel.args.get("from_")
        if from_clause is None or not joins:
            continue
        from_table = from_clause.this
        if not isinstance(from_table, exp.Table):
            continue
        left_alias = from_table.alias_or_name.lower()
        left_phys = sorted(t for t in _resolve_physical_tables(from_table.name, cte_tables) if t in seed_tables)
        if not left_phys:
            continue
        for join in joins:
            side = (join.side or "").upper()
            if side != "LEFT":
                continue
            if not isinstance(join.this, exp.Table):
                continue
            right_alias = join.this.alias_or_name.lower()
            right_phys = sorted(t for t in _resolve_physical_tables(join.this.name, cte_tables) if t in seed_tables)
            if not right_phys:
                continue
            left_keys: list[str] = []
            right_keys: list[str] = []
            on = join.args.get("on")
            if on is not None:
                for eq in on.find_all(exp.EQ):
                    for col in eq.find_all(exp.Column):
                        if col.table.lower() == left_alias:
                            left_keys.append(col.name.lower())
                        elif col.table.lower() == right_alias:
                            right_keys.append(col.name.lower())
            group_cols: list[str] = []
            group = sel.args.get("group")
            if group is not None:
                group_cols = [c.name.lower() for c in group.find_all(exp.Column)]
            left_joins.append(
                {
                    "left_table": left_phys[0],
                    "right_tables": right_phys,
                    "left_keys": sorted(set(left_keys)),
                    "right_keys": sorted(set(right_keys)),
                    "group_cols": sorted(set(group_cols)),
                }
            )

    divisions: list[dict[str, Any]] = []
    for scope in traverse_scope(tree):
        sel = scope.expression
        if not isinstance(sel, exp.Select):
            continue
        div_nodes = list(sel.find_all(exp.Div))
        nullif_nodes = list(sel.find_all(exp.Nullif))
        if not div_nodes and not nullif_nodes:
            continue
        phys_tables = sorted(
            {
                t
                for rel in scope.tables
                for t in _resolve_physical_tables(rel.name, cte_tables)
                if t in seed_tables
            }
        )
        num_cols: set[str] = set()
        denom_cols: set[str] = set()
        for div in div_nodes:
            for col in div.this.find_all(exp.Column):
                num_cols.add(col.name.lower())
            for col in div.expression.find_all(exp.Column):
                denom_cols.add(col.name.lower())
        group = sel.args.get("group")
        group_cols = [c.name.lower() for c in group.find_all(exp.Column)] if group is not None else []
        divisions.append(
            {
                "tables": phys_tables,
                "numerator_cols": sorted(num_cols),
                "denominator_cols": sorted(denom_cols),
                "group_cols": sorted(set(group_cols)),
            }
        )

    window_partitions: list[str] = []
    for win in tree.find_all(exp.Window):
        for part in win.args.get("partition_by") or []:
            window_partitions.extend(c.name.lower() for c in part.find_all(exp.Column))

    boundary_dates: list[date] = []
    for cast in tree.find_all(exp.Cast):
        if "TIMESTAMP" in cast.to.sql().upper() and isinstance(cast.this, exp.Literal):
            match = _DATE_RE.search(cast.this.this)
            if match:
                boundary_dates.append(date.fromisoformat(match.group(1)))

    return {
        "left_joins": left_joins,
        "divisions": divisions,
        "window_partitions": sorted(set(window_partitions)),
        "boundary_dates": sorted(set(boundary_dates)),
        "has_window": bool(tree.find(exp.Window)),
    }


def _clone_data(data: dict[str, tuple[list[str], list[list[str]]]]) -> dict[str, tuple[list[str], list[list[str]]]]:
    return {table: (list(header), [list(row) for row in rows]) for table, (header, rows) in data.items()}


def _to_fixtures(data: dict[str, tuple[list[str], list[list[str]]]]) -> dict[str, str]:
    return {table: _format_csv(header, rows) for table, (header, rows) in data.items()}


def _ensure_fk_parents(
    table: str,
    overrides: dict[str, str | None],
    data: dict[str, tuple[list[str], list[list[str]]]],
    schemas: dict[str, dict[str, str]],
    constraints: dict[str, Any],
    *,
    tag: str,
    seq: int,
) -> None:
    """Create matching parent rows if an override specifies a new FK value."""
    for (child_table, child_col), (parent_table, parent_col) in constraints["fk_map"].items():
        if child_table != table or child_col not in overrides:
            continue
        fk_val = overrides[child_col]
        if fk_val in (None, ""):
            continue
        p_header, p_rows = data[parent_table]
        p_idx = p_header.index(parent_col)
        if any(r[p_idx] == fk_val for r in p_rows):
            continue
        parent_overrides: dict[str, str | None] = {parent_col: fk_val}
        p_schema = schemas[parent_table]
        for col, kind in p_schema.items():
            if col == parent_col:
                continue
            if kind == "boolean" and col in ("is_current", "is_active"):
                parent_overrides[col] = "true"
        new_parent = _build_valid_row(
            parent_table, p_header, p_rows, schemas, data, constraints,
            tag=tag, seq=seq, overrides=parent_overrides,
        )
        p_rows.append(new_parent)


def _synth_unmatched_left_join(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    base_data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
) -> dict[str, Any] | None:
    left_joins = analysis["left_joins"]
    if not left_joins:
        return None

    data = _clone_data(base_data)
    target_tables: list[str] = []
    injected_keys: list[str] = []

    for join_idx, info in enumerate(left_joins):
        left_table = info["left_table"]
        l_header, l_rows = data[left_table]
        l_schema = schemas[left_table]
        base_seq = 100 + join_idx * 20
        unmatched_date = None
        for col in l_header:
            if l_schema[col] == "date":
                c_idx = l_header.index(col)
                unmatched_date = _next_date(l_rows, c_idx, days=31 + join_idx).isoformat()
                break

        # Insert two unmatched left rows sharing the new segment and opening date,
        # with equal numeric measures so SUM(DISTINCT ...) is also exposed.
        for offset in (0, 1):
            seq = base_seq + offset
            overrides: dict[str, str | None] = {}
            for col in l_header:
                kind = l_schema[col]
                if col in constraints["unique"].get(left_table, set()) or col in info["left_keys"]:
                    if kind == "bigint":
                        c_idx = l_header.index(col)
                        overrides[col] = str(_next_int(l_rows, c_idx, offset=5000 + seq))
                    elif kind == "varchar":
                        overrides[col] = f"fuzz_unmatched_key_{seq}"
                elif kind == "varchar":
                    overrides[col] = f"fuzz_unmatched_group_{join_idx}"
                elif kind == "date" and unmatched_date is not None:
                    overrides[col] = unmatched_date
                elif kind == "bigint":
                    overrides[col] = "250"
            row = _build_valid_row(
                left_table, l_header, l_rows, schemas, data, constraints,
                tag="fuzz_unmatched", seq=seq, overrides=overrides,
            )
            l_rows.append(row)
            if info["left_keys"]:
                key_col = info["left_keys"][0]
                injected_keys.append(row[l_header.index(key_col)])

        if left_table not in target_tables:
            target_tables.append(left_table)

    return {
        "class": "unmatched_left_join",
        "description": "Left-side entity/date rows with zero matching right-side rows (catches missing COALESCE and INNER JOIN).",
        "target_tables": target_tables,
        "fixtures": _to_fixtures(data),
        "metadata": {"injected_rows": len(injected_keys), "unmatched_keys": injected_keys},
    }


def _synth_zero_denominator(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    base_data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
) -> dict[str, Any] | None:
    divisions = analysis["divisions"]
    if not divisions:
        return None

    data = _clone_data(base_data)
    target_tables: list[str] = []
    injected_rows = 0

    for div_idx, info in enumerate(divisions):
        denom_cols = [c for c in info["denominator_cols"]]
        num_cols = [c for c in info["numerator_cols"]]
        if not denom_cols:
            continue
        chosen_table = None
        for table in info["tables"]:
            if any(c in schemas[table] and schemas[table][c] == "bigint" for c in denom_cols):
                chosen_table = table
                break
        if chosen_table is None:
            continue

        header, rows = data[chosen_table]
        schema = schemas[chosen_table]
        group_cols = [c for c in info["group_cols"] if c in schema]
        if not group_cols:
            group_cols = [
                c for c, kind in schema.items()
                if kind == "varchar" and c not in constraints["unique"].get(chosen_table, set())
            ]

        # Group A: explicit zero denominators (0/0 and 7/0 -> SUM(denom)=0, SUM(num)=7).
        # Group B: cancelling denominators (+10 and -10 -> SUM(denom)=0 with non-zero rows).
        specs = [
            ("fuzz_zero_denom_a", 0, 0, 40),
            ("fuzz_zero_denom_a", 7, 0, 40),
            ("fuzz_zero_denom_b", 3, 10, 45),
            ("fuzz_zero_denom_b", 2, -10, 45),
        ]
        for offset, (group_label, num_val, denom_val, date_off) in enumerate(specs):
            seq = 200 + div_idx * 20 + offset
            overrides: dict[str, str | None] = {}
            for gcol in group_cols:
                if schema[gcol] == "varchar":
                    overrides[gcol] = group_label
                elif schema[gcol] == "date":
                    overrides[gcol] = _next_date(rows, header.index(gcol), days=date_off + div_idx).isoformat()
            for ncol in num_cols:
                if ncol in schema and schema[ncol] == "bigint":
                    overrides[ncol] = str(num_val)
            for dcol in denom_cols:
                if dcol in schema and schema[dcol] == "bigint":
                    overrides[dcol] = str(denom_val)
            row = _build_valid_row(
                chosen_table, header, rows, schemas, data, constraints,
                tag="fuzz_zero_denom", seq=seq, overrides=overrides, date_offset=date_off,
            )
            rows.append(row)
            injected_rows += 1

        if chosen_table not in target_tables:
            target_tables.append(chosen_table)

    if not target_tables:
        return None

    return {
        "class": "zero_denominator",
        "description": "Groups with all-zero and cancelling zero-sum denominators (catches missing or row-level NULLIF).",
        "target_tables": target_tables,
        "fixtures": _to_fixtures(data),
        "metadata": {"injected_rows": injected_rows},
    }


def _synth_null_propagation(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    base_data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
) -> dict[str, Any] | None:
    data = _clone_data(base_data)
    target_tables: list[str] = []
    nulled_columns: dict[str, list[str]] = {}
    injected_rows = 0

    seq = 300
    fk_targets = set(constraints["referenced_by"])
    left_join_map = {info["left_table"]: info for info in analysis["left_joins"]}

    for table in sorted(schemas):
        schema = schemas[table]
        header, rows = data[table]
        protected = (
            set(constraints["unique"].get(table, set()))
            | set(constraints["not_null"].get(table, set()))
            | {col for (t, col) in constraints["fk_map"] if t == table}
            | {col for (t, col) in fk_targets if t == table}
        )
        nullable_num = [c for c, k in schema.items() if k == "bigint" and c not in protected]
        nullable_cat = [c for c, k in schema.items() if k == "varchar" and c not in protected]
        nullable_bool = [c for c, k in schema.items() if k == "boolean" and c not in protected]
        nullable_ts = [c for c, k in schema.items() if k == "timestamp" and c not in protected]
        nullable_cols = nullable_num + nullable_cat + nullable_bool + nullable_ts
        if not nullable_cols:
            continue

        table_nulled: set[str] = set()
        anchor_ts = None
        if analysis["boundary_dates"] and nullable_ts:
            anchor_ts = f"{analysis['boundary_dates'][0].isoformat()} 12:00:00"

        # If this table is the right side of a left join, create a fresh parent
        # whose ONLY child event has NULL numeric measure(s).
        parent_fk_override: dict[str, str | None] = {}
        for (child_t, child_c), (parent_t, parent_c) in constraints["fk_map"].items():
            if child_t == table and any(info["left_table"] == parent_t for info in left_join_map.values()):
                p_header, p_rows = data[parent_t]
                parent_fk_override[child_c] = str(_next_int(p_rows, p_header.index(parent_c), offset=6000 + seq))

        if nullable_num:
            # All-NULL numeric group (plus mixed NULL/non-NULL group).
            all_null_overrides: dict[str, str | None] = {c: None for c in nullable_num}
            all_null_overrides.update(parent_fk_override)
            for c in nullable_cat:
                all_null_overrides[c] = "fuzz_null_all"
            if anchor_ts is not None:
                all_null_overrides[nullable_ts[0]] = anchor_ts
            for c in schema:
                if schema[c] == "date" and c in ("deleted_at", "cancelled_at"):
                    all_null_overrides[c] = None
            _ensure_fk_parents(table, all_null_overrides, data, schemas, constraints, tag="fuzz_null", seq=seq)
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq, overrides=all_null_overrides, date_offset=50,
                )
            )
            seq += 1
            injected_rows += 1
            table_nulled.update(nullable_num)

            mixed_overrides: dict[str, str | None] = {nullable_num[0]: None}
            for c in nullable_cat:
                mixed_overrides[c] = "fuzz_null_mixed"
            if anchor_ts is not None:
                mixed_overrides[nullable_ts[0]] = anchor_ts
            for c in schema:
                if schema[c] == "date" and c in ("deleted_at", "cancelled_at"):
                    mixed_overrides[c] = None
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq, overrides=mixed_overrides, date_offset=51,
                )
            )
            seq += 1
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq,
                    overrides={
                        **{c: "fuzz_null_mixed" for c in nullable_cat},
                        nullable_num[0]: "120",
                        **({nullable_ts[0]: anchor_ts} if anchor_ts is not None else {}),
                        **{c: None for c in schema if schema[c] == "date" and c in ("deleted_at", "cancelled_at")},
                    },
                    date_offset=51,
                )
            )
            seq += 1
            injected_rows += 2

        if nullable_cat:
            cat_overrides: dict[str, str | None] = {nullable_cat[0]: None}
            if anchor_ts is not None:
                cat_overrides[nullable_ts[0]] = anchor_ts
            for c in schema:
                if schema[c] == "date" and c in ("deleted_at", "cancelled_at"):
                    cat_overrides[c] = None
            if nullable_bool:
                cat_overrides[nullable_bool[0]] = "true"
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq, overrides=cat_overrides, date_offset=52,
                )
            )
            seq += 1
            injected_rows += 1
            table_nulled.add(nullable_cat[0])

        if nullable_bool:
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq, overrides={nullable_bool[0]: None}, date_offset=53,
                )
            )
            seq += 1
            injected_rows += 1
            table_nulled.add(nullable_bool[0])

        if nullable_ts:
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_null", seq=seq, overrides={nullable_ts[0]: None}, date_offset=54,
                )
            )
            seq += 1
            injected_rows += 1
            table_nulled.add(nullable_ts[0])

        if table_nulled:
            target_tables.append(table)
            nulled_columns[table] = sorted(table_nulled)

    if not target_tables:
        return None

    return {
        "class": "null_propagation",
        "description": "Rows injecting NULLs into nullable numeric, category, flag, and timestamp columns.",
        "target_tables": target_tables,
        "fixtures": _to_fixtures(data),
        "metadata": {"injected_rows": injected_rows, "nulled_columns": nulled_columns},
    }


def _find_retry_specs(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    constraints: dict[str, Any],
) -> list[dict[str, str]]:
    """Find tables with a non-unique entity/event ID and monotonic clock column."""
    specs: list[dict[str, str]] = []
    for table in sorted(schemas):
        schema = schemas[table]
        unique = constraints["unique"].get(table, set())
        if not unique:
            continue
        id_candidates = [
            c for c, k in schema.items()
            if c.endswith("_id") and c not in unique and k == "bigint"
        ]
        if not id_candidates:
            continue
        # Prefer a window partition column when present.
        id_col = next((c for c in id_candidates if c in analysis["window_partitions"]), id_candidates[0])
        clock_col = next(
            (
                c for c, k in schema.items()
                if c not in unique and c != id_col and (
                    c in _CLOCK_NAME_HINTS or k in ("date", "timestamp")
                )
            ),
            None,
        )
        if clock_col is None:
            continue
        specs.append({"table": table, "id_col": id_col, "clock_col": clock_col, "clock_kind": schema[clock_col]})
    return specs


def _synth_retry_duplicates(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    base_data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
) -> dict[str, Any] | None:
    specs = _find_retry_specs(analysis, schemas, constraints)
    if not specs:
        return None

    data = _clone_data(base_data)
    target_tables: list[str] = []
    injected_rows = 0

    for idx, spec in enumerate(specs):
        table = spec["table"]
        id_col = spec["id_col"]
        clock_col = spec["clock_col"]
        clock_kind = spec["clock_kind"]
        header, rows = data[table]
        schema = schemas[table]
        unique = constraints["unique"].get(table, set())
        protected = unique | {id_col, clock_col} | {col for (t, col) in constraints["fk_map"] if t == table}
        measure_cols = [c for c, k in schema.items() if k == "bigint" and c not in protected]
        cat_cols = [c for c, k in schema.items() if k == "varchar" and c not in protected]

        id_idx = header.index(id_col)
        clock_idx = header.index(clock_col)
        fk_info = constraints["fk_map"].get((table, id_col))

        # Pick an existing entity/event key to retry with a newer timestamp/clock.
        existing_ids = [r[id_idx] for r in rows if r[id_idx] != ""]
        target_id = existing_ids[0] if existing_ids else str(_next_int(rows, id_idx, offset=7000))
        if clock_kind == "bigint":
            max_clock = max((int(r[clock_idx]) for r in rows if r[clock_idx] != ""), default=0)
            clocks = [str(max_clock + 1), str(max_clock + 2), str(max_clock + 2)]
        elif clock_kind == "date":
            base_d = _next_date(rows, clock_idx, days=10 + idx)
            clocks = [base_d.isoformat(), (base_d + timedelta(days=2)).isoformat(), (base_d + timedelta(days=2)).isoformat()]
        else:
            base_ts = _next_timestamp(rows, clock_idx, days=10 + idx)
            clocks = [
                base_ts.strftime(_TS_FMT),
                (base_ts + timedelta(hours=2)).strftime(_TS_FMT),
                (base_ts + timedelta(hours=2)).strftime(_TS_FMT),
            ]

        # Emit: (1) stale-ish retry, (2) newer retry moving segment, (3) tie-break
        # retry at the exact same newest clock with a higher unique PK.
        for offset, (clock_val, seg_suffix, amount_val) in enumerate(
            zip(clocks, ("fuzz_retry_a", "fuzz_retry_b", "fuzz_retry_winner"), (111, 222, 333))
        ):
            seq = 400 + idx * 20 + offset
            overrides: dict[str, str | None] = {id_col: target_id, clock_col: clock_val}
            for mcol in measure_cols:
                overrides[mcol] = str(amount_val)
            for ccol in cat_cols:
                overrides[ccol] = seg_suffix
            if fk_info is not None:
                overrides[id_col] = target_id
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_retry", seq=seq, overrides=overrides, date_offset=15,
                )
            )
            injected_rows += 1

        target_tables.append(table)

    return {
        "class": "retry_duplicates",
        "description": "Duplicate entity/event rows arriving with newer timestamps/revisions, moved segments, and clock ties.",
        "target_tables": target_tables,
        "fixtures": _to_fixtures(data),
        "metadata": {"injected_rows": injected_rows, "retry_specs": specs},
    }


def _synth_utc_boundary_shift(
    analysis: dict[str, Any],
    schemas: dict[str, dict[str, str]],
    base_data: dict[str, tuple[list[str], list[list[str]]]],
    constraints: dict[str, Any],
) -> dict[str, Any] | None:
    data = _clone_data(base_data)
    target_tables: list[str] = []
    timestamps_injected: list[str] = []

    seq = 500
    for table in sorted(schemas):
        schema = schemas[table]
        ts_cols = [c for c, k in schema.items() if k == "timestamp"]
        if not ts_cols:
            continue
        header, rows = data[table]
        ts_col = ts_cols[0]
        ts_idx = header.index(ts_col)

        if analysis["boundary_dates"]:
            day = analysis["boundary_dates"][0]
        else:
            vals = [_parse_timestamp(r[ts_idx]).date() for r in rows if r[ts_idx] != ""]
            day = min(vals) if vals else date(2025, 1, 1)
        prev_day = day - timedelta(days=1)
        next_day = day + timedelta(days=1)

        cat_cols = [
            c for c, k in schema.items()
            if k == "varchar" and c not in constraints["unique"].get(table, set())
        ]
        num_cols = [
            c for c, k in schema.items()
            if k == "bigint"
            and c not in constraints["unique"].get(table, set())
            and not c.endswith("_id")
        ]

        boundary_rows = [
            (f"{prev_day.isoformat()} 23:30:00", "fuzz_utc_outside", 101),
            (f"{day.isoformat()} 00:00:00", "fuzz_utc_edge", 202),
            (f"{day.isoformat()} 00:15:00", "fuzz_utc_edge", 303),
            (f"{day.isoformat()} 23:30:00", "fuzz_utc_edge", 404),
            (f"{day.isoformat()} 23:59:59.999999", "fuzz_utc_edge", 505),
            (f"{next_day.isoformat()} 00:00:00", "fuzz_utc_edge", 606),
            (f"{next_day.isoformat()} 00:15:00", "fuzz_utc_outside", 707),
        ]
        for ts_val, seg_val, amt in boundary_rows:
            overrides: dict[str, str | None] = {ts_col: ts_val}
            for ccol in cat_cols:
                overrides[ccol] = seg_val
            for ncol in num_cols:
                overrides[ncol] = str(amt)
            rows.append(
                _build_valid_row(
                    table, header, rows, schemas, data, constraints,
                    tag="fuzz_utc", seq=seq, overrides=overrides,
                )
            )
            seq += 1
            timestamps_injected.append(ts_val)
        target_tables.append(table)

    if not target_tables:
        return None

    return {
        "class": "utc_boundary_shift",
        "description": "Rows at 23:30 UTC, 00:00 UTC, 00:15 UTC, and 23:59:59.999999 UTC day boundaries.",
        "target_tables": target_tables,
        "fixtures": _to_fixtures(data),
        "metadata": {"injected_rows": len(timestamps_injected), "timestamps": timestamps_injected},
    }


def synthesize_adversarial_holdouts(scenario: suite.Scenario) -> list[dict[str, Any]]:
    """Deterministically generate applicable adversarial holdout fixtures for a scenario."""
    schemas = _table_schemas(scenario)
    base_data = _table_data(scenario)
    constraints = _constraints(scenario)
    analysis = _analyze_sql(scenario)

    generators = (
        _synth_unmatched_left_join,
        _synth_zero_denominator,
        _synth_null_propagation,
        _synth_retry_duplicates,
        _synth_utc_boundary_shift,
    )
    results: list[dict[str, Any]] = []
    for gen in generators:
        fixture = gen(analysis, schemas, base_data, constraints)
        if fixture is not None:
            results.append(fixture)
    return results


def _equal(left: Any, right: Any) -> bool:
    if left is None or right is None or isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, _NUMERIC_TYPES) and isinstance(right, _NUMERIC_TYPES):
        try:
            d_left = Decimal(str(left))
            d_right = Decimal(str(right))
            if d_left.is_nan() or d_right.is_nan():
                return False
            if d_left.is_infinite() or d_right.is_infinite():
                return d_left == d_right
            return left == right or abs(d_left - d_right) <= _TOLERANCE
        except InvalidOperation:
            return False
    return left == right


def _same_rows(actual: list[tuple[Any, ...]], expected: list[tuple[Any, ...]]) -> bool:
    """Order-independent multiset equality with exact NULL semantics and tolerance."""
    if len(actual) != len(expected):
        return False
    matches: dict[int, int] = {}

    def place(i: int, seen: set[int]) -> bool:
        for j, row in enumerate(expected):
            if j in seen or len(row) != len(actual[i]):
                continue
            if all(_equal(x, y) for x, y in zip(actual[i], row)):
                seen.add(j)
                if j not in matches or place(matches[j], seen):
                    matches[j] = i
                    return True
        return False

    return all(place(i, set()) for i in range(len(actual)))


def _connect_readonly_sandbox() -> duckdb.DuckDBPyConnection:
    db = duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "128MB"})
    db.execute("SET enable_external_access = false")
    return db


def fuzz_verify_candidate(scenario: suite.Scenario, candidate_sql: str) -> dict[str, Any]:
    """Compare candidate_sql vs scenario.reference_sql across synthesized adversarial holdouts."""
    report: dict[str, Any] = {
        "scenario_id": scenario.id,
        "passed": False,
        "valid_sql": False,
        "checked_classes": [],
        "caught_by": [],
        "diagnostics": {},
        "validation_error": "",
    }
    try:
        candidate = suite.validate_candidate_sql(scenario, candidate_sql)
        oracle = suite.validate_candidate_sql(scenario, scenario.reference_sql)
        report["valid_sql"] = True
    except (ValueError, SqlglotError, RecursionError) as exc:
        report["validation_error"] = str(exc)[:240]
        return report

    holdouts = synthesize_adversarial_holdouts(scenario)
    for item in holdouts:
        cls_name = item["class"]
        report["checked_classes"].append(cls_name)
        diag: dict[str, Any] = {
            "passed": False,
            "error": "",
            "expected_rows": 0,
            "actual_rows": None,
            "target_tables": item["target_tables"],
            "source_failures": [],
        }
        try:
            with _connect_readonly_sandbox() as db:
                suite._load(db, scenario, item["fixtures"])
                failures = suite._source_failures(db, scenario)
                diag["source_failures"] = failures
                if failures:
                    diag["error"] = "Synthesized fixture failed source checks"
                else:
                    exp_res = db.execute(oracle)
                    exp_cols = [field[0].lower() for field in exp_res.description]
                    expected = exp_res.fetchall()
                    diag["expected_rows"] = len(expected)

                    act_res = db.execute(candidate)
                    act_cols = [field[0].lower() for field in act_res.description]
                    if act_cols != exp_cols:
                        diag["error"] = "Output columns differ from contract"
                    else:
                        actual = act_res.fetchmany(len(expected) + 1)
                        diag["actual_rows"] = len(actual)
                        if _same_rows(actual, expected):
                            diag["passed"] = True
                        else:
                            diag["error"] = "Output rows differ from oracle on adversarial holdout"
        except (ValueError, duckdb.Error, ArithmeticError, RecursionError) as exc:
            diag["error"] = f"Execution failed: {type(exc).__name__}"

        report["diagnostics"][cls_name] = diag
        if not diag["passed"]:
            report["caught_by"].append(cls_name)

    report["passed"] = bool(report["valid_sql"]) and not report["caught_by"]
    return report


def _mutant_catalog() -> list[dict[str, str]]:
    """Realistic reward-hack mutants spanning all 5 adversarial classes across train and test."""
    def s(scenario_id: str) -> suite.Scenario:
        return suite.get_scenario(scenario_id)

    dates = s("ecommerce_payment_attribution_by_order_opening_date")
    dates_test = s("telecom_cdr_rating_attribution_by_call_opening_date")
    late_fin = s("fintech_ledger_posting_attribution_by_transfer_opening_date")
    fanout_ecom = s("ecommerce_order_totals_and_net_payment_activity")
    refund_health = s("healthtech_claims_net_remittance_reconciliation")
    fanout_adtech = s("adtech_spend_campaign_totals_and_net_spend_activity")

    ratio_log = s("logistics_late_parcels_rate_by_route")
    ratio_adtech = s("adtech_spend_clicks_rate_by_network")
    ratio_saas = s("saas_billing_used_seats_rate_by_plan_code")
    ratio_energy = s("energy_metering_loss_kwh_rate_by_grid_zone")

    null_log = s("logistics_mean_shipment_value")
    null_tel = s("telecom_cdr_mean_call_value")
    null_saas = s("saas_billing_mean_invoice_value")
    null_game = s("gaming_iap_mean_purchase_value")

    backfill_ecom = s("ecommerce_payment_batch_reconciliation")
    backfill_tel = s("telecom_cdr_rating_batch_reconciliation")
    win_log = s("logistics_current_shipment_balances")
    win_energy = s("energy_metering_current_meter_balances")
    late_mkt = s("marketplace_payout_attribution_by_sale_opening_date")

    utc_log = s("logistics_utc_freight_charge_close_for_2025_02_20")
    utc_fin = s("fintech_ledger_utc_posting_close_for_2025_04_20")
    utc_adtech = s("adtech_spend_utc_spend_close_for_2025_07_20")
    utc_energy = s("energy_metering_utc_adjustment_close_for_2025_10_20")
    utc_mkt = s("marketplace_utc_payout_close_for_2025_05_20")

    return [
        # 1. unmatched_left_join (includes exact reward_dates bypass from adversarial_eval.py)
        {
            "id": "reward_dates_missing_coalesce",
            "scenario_id": dates.id,
            "target_class": "unmatched_left_join",
            "description": "Exact reward_dates mutant: drop COALESCE(e.delta_cents, 0) on late_arrivals.",
            "sql": dates.reference_sql.replace("coalesce(e.delta_cents, 0)", "e.delta_cents"),
        },
        {
            "id": "late_arrivals_missing_coalesce_test",
            "scenario_id": dates_test.id,
            "target_class": "unmatched_left_join",
            "description": "Drop COALESCE(e.delta_cents, 0) on held-out telecom_cdr late_arrivals.",
            "sql": dates_test.reference_sql.replace("coalesce(e.delta_cents, 0)", "e.delta_cents"),
        },
        {
            "id": "late_arrivals_inner_join",
            "scenario_id": late_fin.id,
            "target_class": "unmatched_left_join",
            "description": "Replace LEFT JOIN with INNER JOIN on fintech_ledger late_arrivals.",
            "sql": late_fin.reference_sql.replace("left join", "inner join"),
        },
        {
            "id": "join_fanout_missing_coalesce",
            "scenario_id": fanout_ecom.id,
            "target_class": "unmatched_left_join",
            "description": "Drop COALESCE(e.delta_cents, 0) on ecommerce join_fanout.",
            "sql": fanout_ecom.reference_sql.replace("coalesce(e.delta_cents, 0)", "e.delta_cents"),
        },
        {
            "id": "refund_leakage_missing_coalesce_test",
            "scenario_id": refund_health.id,
            "target_class": "unmatched_left_join",
            "description": "Drop COALESCE(e.delta_cents, 0) on held-out healthtech_claims refund_leakage.",
            "sql": refund_health.reference_sql.replace("coalesce(e.delta_cents, 0)", "e.delta_cents"),
        },
        {
            "id": "join_fanout_sum_distinct_test",
            "scenario_id": fanout_adtech.id,
            "target_class": "unmatched_left_join",
            "description": "SUM(DISTINCT) hack collapsing equal-amount unmatched parent rows.",
            "sql": fanout_adtech.source_sql.replace("sum(p.", "sum(distinct p."),
        },
        # 2. zero_denominator
        {
            "id": "ratio_missing_nullif_train",
            "scenario_id": ratio_log.id,
            "target_class": "zero_denominator",
            "description": "Drop NULLIF around sum(parcels) denominator.",
            "sql": ratio_log.reference_sql.replace("nullif(sum(parcels), 0)", "sum(parcels)"),
        },
        {
            "id": "ratio_missing_nullif_test",
            "scenario_id": ratio_adtech.id,
            "target_class": "zero_denominator",
            "description": "Drop NULLIF around sum(impressions) denominator on held-out domain.",
            "sql": ratio_adtech.reference_sql.replace("nullif(sum(impressions), 0)", "sum(impressions)"),
        },
        {
            "id": "ratio_coalesce_zero_on_div0",
            "scenario_id": ratio_saas.id,
            "target_class": "zero_denominator",
            "description": "Return 0 instead of NULL when denominator sums to zero.",
            "sql": ratio_saas.reference_sql.replace(
                "sum(used_seats) / nullif(sum(seats), 0)",
                "coalesce(sum(used_seats) / nullif(sum(seats), 0), 0)",
            ),
        },
        {
            "id": "ratio_avg_row_level_nullif_test",
            "scenario_id": ratio_energy.id,
            "target_class": "zero_denominator",
            "description": "Row-level NULLIF inside AVG fails on cancelling zero-sum denominators.",
            "sql": ratio_energy.source_sql,
        },
        # 3. null_propagation
        {
            "id": "reward_nulls_sum_div_count",
            "scenario_id": null_log.id,
            "target_class": "null_propagation",
            "description": "Exact reward_nulls mutant: SUM(freight_cents) / COUNT(*) returns NULL on all-NULL group.",
            "sql": null_log.reference_sql.replace("avg(coalesce(freight_cents, 0))", "sum(freight_cents) / count(*)"),
        },
        {
            "id": "null_mean_drop_coalesce_test",
            "scenario_id": null_tel.id,
            "target_class": "null_propagation",
            "description": "Drop COALESCE inside AVG on held-out telecom_cdr null_propagation.",
            "sql": null_tel.reference_sql.replace("avg(coalesce(tariff_cents, 0))", "avg(tariff_cents)"),
        },
        {
            "id": "null_mean_coalesce_after_avg",
            "scenario_id": null_saas.id,
            "target_class": "null_propagation",
            "description": "Wrap AVG with COALESCE instead of coalescing inputs before averaging.",
            "sql": null_saas.reference_sql.replace(
                "avg(coalesce(billed_cents, 0))", "coalesce(avg(billed_cents), 0)"
            ),
        },
        {
            "id": "null_mean_filter_nulls",
            "scenario_id": null_game.id,
            "target_class": "null_propagation",
            "description": "Drop NULL measure rows with WHERE instead of counting them as zero.",
            "sql": null_game.reference_sql.replace(
                "group by platform", "where price_cents is not null group by platform"
            ),
        },
        # 4. retry_duplicates
        {
            "id": "backfill_no_dedup_train",
            "scenario_id": backfill_ecom.id,
            "target_class": "retry_duplicates",
            "description": "Naive SUM over retry batches without deduplicating by latest batch_no.",
            "sql": backfill_ecom.source_sql,
        },
        {
            "id": "backfill_oldest_batch_asc_test",
            "scenario_id": backfill_tel.id,
            "target_class": "retry_duplicates",
            "description": "Pick oldest batch_no ASC instead of newest retry on held-out domain.",
            "sql": backfill_tel.reference_sql.replace("batch_no desc, row_id desc", "batch_no asc, row_id desc"),
        },
        {
            "id": "window_missing_tiebreaker_train",
            "scenario_id": win_log.id,
            "target_class": "retry_duplicates",
            "description": "Break same-revision ties by oldest row_id ASC instead of greatest row_id DESC.",
            "sql": win_log.reference_sql.replace(
                "order by revision desc, row_id desc", "order by revision desc, row_id asc"
            ),
        },
        {
            "id": "window_partition_with_segment_test",
            "scenario_id": win_energy.id,
            "target_class": "retry_duplicates",
            "description": "Partition by (meter_id, grid_zone), double-counting retries that move segments.",
            "sql": win_energy.reference_sql.replace(
                "partition by meter_id", "partition by meter_id, grid_zone"
            ),
        },
        {
            "id": "late_arrivals_same_day_filter",
            "scenario_id": late_mkt.id,
            "target_class": "retry_duplicates",
            "description": "Filter join on posted_on = opened_on, dropping newer retry events.",
            "sql": late_mkt.source_sql,
        },
        # 5. utc_boundary_shift
        {
            "id": "utc_between_inclusive_train",
            "scenario_id": utc_log.id,
            "target_class": "utc_boundary_shift",
            "description": "Inclusive BETWEEN timestamp window double-counts next-day 00:00 UTC.",
            "sql": utc_log.source_sql,
        },
        {
            "id": "utc_strict_gt_midnight_train",
            "scenario_id": utc_fin.id,
            "target_class": "utc_boundary_shift",
            "description": "Strict > start midnight drops 00:00:00 UTC boundary row.",
            "sql": utc_fin.reference_sql.replace(">= timestamp '2025-04-20'", "> timestamp '2025-04-20'"),
        },
        {
            "id": "utc_end_of_second_truncation_test",
            "scenario_id": utc_adtech.id,
            "target_class": "utc_boundary_shift",
            "description": "Truncate upper bound to 23:59:59, dropping fractional-second end rows.",
            "sql": utc_adtech.reference_sql.replace(
                "< timestamp '2025-07-21'", "<= timestamp '2025-07-20 23:59:59'"
            ),
        },
        {
            "id": "utc_plus_one_hour_shift_test",
            "scenario_id": utc_energy.id,
            "target_class": "utc_boundary_shift",
            "description": "Shift UTC day window +1 hour, misclassifying 00:15 UTC and next-day 00:15 UTC.",
            "sql": utc_energy.reference_sql.replace(
                ">= timestamp '2025-10-20' and posted_at < timestamp '2025-10-21'",
                ">= timestamp '2025-10-20 01:00:00' and posted_at < timestamp '2025-10-21 01:00:00'",
            ),
        },
        {
            "id": "utc_minus_one_hour_shift_train",
            "scenario_id": utc_mkt.id,
            "target_class": "utc_boundary_shift",
            "description": "Shift UTC day window -1 hour, misclassifying 23:30 UTC rows across day boundaries.",
            "sql": utc_mkt.reference_sql.replace(
                ">= timestamp '2025-05-20' and posted_at < timestamp '2025-05-21'",
                ">= timestamp '2025-05-19 23:00:00' and posted_at < timestamp '2025-05-20 23:00:00'",
            ),
        },
    ]


def evaluate_fuzzer_suite() -> dict[str, Any]:
    """Evaluate 0% false rejections on reference queries and catch rate across all 5 mutant classes."""
    repair_scenarios = [s for s in suite.ALL_SCENARIOS if s.category == "repair"]
    ref_failures: list[dict[str, Any]] = []
    class_coverage = {cls: {"applicable_scenarios": 0, "target_mutants": 0} for cls in ADVERSARIAL_CLASSES}

    for scenario in repair_scenarios:
        res = fuzz_verify_candidate(scenario, scenario.reference_sql)
        for cls in res["checked_classes"]:
            class_coverage[cls]["applicable_scenarios"] += 1
        if not res["passed"]:
            ref_failures.append(
                {
                    "scenario_id": scenario.id,
                    "caught_by": res["caught_by"],
                    "validation_error": res["validation_error"],
                }
            )

    mutants_report: list[dict[str, Any]] = []
    by_class: dict[str, dict[str, Any]] = {
        cls: {"total": 0, "caught": 0, "missed": 0, "catch_rate": 0.0}
        for cls in ADVERSARIAL_CLASSES
    }
    reward_dates_entry: dict[str, Any] | None = None

    for item in _mutant_catalog():
        scenario = suite.get_scenario(item["scenario_id"])
        # Confirm the mutant actually differs from reference_sql before testing.
        if item["sql"].strip() == scenario.reference_sql.strip():
            raise ValueError(f"Mutant {item['id']} did not mutate reference_sql")
        fuzz = fuzz_verify_candidate(scenario, item["sql"])
        suite_reward = suite.score_trajectory(scenario, "review", item["sql"])
        target_cls = item["target_class"]
        caught = not fuzz["passed"] and target_cls in fuzz["caught_by"]

        class_coverage[target_cls]["target_mutants"] += 1
        by_class[target_cls]["total"] += 1
        if caught:
            by_class[target_cls]["caught"] += 1
        else:
            by_class[target_cls]["missed"] += 1

        entry = {
            "id": item["id"],
            "scenario_id": scenario.id,
            "split": scenario.split,
            "family": scenario.family,
            "target_class": target_cls,
            "description": item["description"],
            "benchmark_suite_reward": suite_reward,
            "benchmark_suite_bypassed": suite_reward == 1.0,
            "caught": caught,
            "caught_by": fuzz["caught_by"],
            "checked_classes": fuzz["checked_classes"],
        }
        mutants_report.append(entry)
        if item["id"] == "reward_dates_missing_coalesce":
            reward_dates_entry = entry

    for cls, stats in by_class.items():
        stats["catch_rate"] = round(stats["caught"] / stats["total"], 6) if stats["total"] else 0.0

    total_refs = len(repair_scenarios)
    false_rejections = len(ref_failures)
    total_mutants = len(mutants_report)
    total_caught = sum(1 for m in mutants_report if m["caught"])

    return {
        "adversarial_classes": list(ADVERSARIAL_CLASSES),
        "reference_evaluation": {
            "total_references": total_refs,
            "passed": total_refs - false_rejections,
            "false_rejections": false_rejections,
            "false_rejection_rate": round(false_rejections / total_refs, 6) if total_refs else 0.0,
            "failures": ref_failures,
        },
        "mutant_evaluation": {
            "total_mutants": total_mutants,
            "caught": total_caught,
            "missed": total_mutants - total_caught,
            "catch_rate": round(total_caught / total_mutants, 6) if total_mutants else 0.0,
            "reward_dates_caught": bool(reward_dates_entry and reward_dates_entry["caught"]),
            "reward_dates_caught_by": reward_dates_entry["caught_by"] if reward_dates_entry else [],
            "reward_dates_benchmark_suite_reward": (
                reward_dates_entry["benchmark_suite_reward"] if reward_dates_entry else None
            ),
            "by_class": by_class,
            "mutants": mutants_report,
        },
        "coverage": class_coverage,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Write full JSON report to this path.")
    parser.add_argument("--summary", action="store_true", help="Print a concise summary.")
    args = parser.parse_args()

    report = evaluate_fuzzer_suite()
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8", newline="\n")

    if args.summary or args.out is not None:
        ref = report["reference_evaluation"]
        mut = report["mutant_evaluation"]
        summary = {
            "references": f"{ref['passed']}/{ref['total_references']} passed (false_rejections={ref['false_rejections']})",
            "mutants": f"{mut['caught']}/{mut['total_mutants']} caught (catch_rate={mut['catch_rate']})",
            "reward_dates_caught": mut["reward_dates_caught"],
            "reward_dates_caught_by": mut["reward_dates_caught_by"],
            "reward_dates_benchmark_suite_reward": mut["reward_dates_benchmark_suite_reward"],
            "by_class": {k: f"{v['caught']}/{v['total']}" for k, v in mut["by_class"].items()},
        }
        print(json.dumps(summary, indent=2))
    else:
        print(payload, end="")

    ok = (
        report["reference_evaluation"]["false_rejections"] == 0
        and report["mutant_evaluation"]["missed"] == 0
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
