"""Domain-held-out SQL repair benchmark. Keep reference_sql and holdout_seeds evaluator-only."""
import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import re
from typing import Literal, NamedTuple

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


@dataclass(frozen=True)
class Scenario:
    id: str
    split: Literal["train", "test"]
    domain: str
    family: str
    category: Literal["repair", "control_healthy", "control_source", "control_ambiguous"]
    expected_status: Literal["review", "no_change", "blocked", "escalate"]
    title: str
    model_name: str
    contract: str
    source_sql: str
    reference_sql: str
    seeds: dict[str, str]
    holdout_seeds: dict[str, str]
    source_checks: list[dict[str, str]]
    ambiguous_reason: str = ""


class Domain(NamedTuple):
    entity: str
    event: str
    segment: str
    labels: str
    numerator: str
    denominator: str
    amount: str


# Each domain owns its entire warehouse namespace and its own metric vocabulary.
DOMAINS = {
    "ecommerce": Domain("order", "payment", "channel", "web store app kiosk", "returns", "units", "order_cents"),
    "logistics": Domain("shipment", "freight_charge", "route", "north east west south", "late_parcels", "parcels", "freight_cents"),
    "saas_billing": Domain("invoice", "receipt", "plan_code", "pro team basic enterprise", "used_seats", "seats", "billed_cents"),
    "fintech_ledger": Domain("transfer", "posting", "rail", "wire sepa swift ach", "rejects", "attempts", "principal_cents"),
    "marketplace": Domain("sale", "payout", "vertical", "art tech books home", "disputes", "sales", "sale_cents"),
    "gaming_iap": Domain("purchase", "store_credit", "platform", "ios pc android console", "buyers", "players", "price_cents"),
    "adtech_spend": Domain("campaign", "spend", "network", "display video search social", "clicks", "impressions", "budget_cents"),
    "telecom_cdr": Domain("call", "rating", "carrier", "atlas nova axis halo", "drops", "calls", "tariff_cents"),
    "travel_bookings": Domain("booking", "collection", "destination", "madrid paris rome lima", "cancellations", "bookings", "fare_cents"),
    "energy_metering": Domain("meter", "adjustment", "grid_zone", "coast plains hills valley", "loss_kwh", "input_kwh", "usage_wh"),
    "healthtech_claims": Domain("claim", "remittance", "payer", "alpha beta gamma delta", "denials", "claims", "allowed_cents"),
}

FAMILIES = (
    "join_fanout", "late_arrivals", "incremental_backfill", "refund_leakage", "scd2_overlap",
    "soft_deletes", "ratio_of_sums", "window_snapshot", "null_propagation", "boundary_tz_drift",
)
STATUS = {"repair": "review", "control_healthy": "no_change",
          "control_source": "blocked", "control_ambiguous": "escalate"}

# Explicit assignments freeze the split even if more domains are added later.
# Columns are repair family numbers (1-based), healthy, upstream fault, ambiguous.
PLAN = {
    "train": {
        "ecommerce":       ((1, 2, 3, 4, 5),    7, None, 9),
        "logistics":       ((6, 7, 8, 9, 10),   1, (4, "relationships"), 0),
        "saas_billing":    ((1, 3, 5, 7, 9),    8, (2, "unique"), 6),
        "fintech_ledger":  ((2, 4, 6, 8, 10),   3, (1, "not_null"), 0),
        "marketplace":     ((1, 4, 6, 7, 10, 2), 0, None, 5),
        "gaming_iap":      ((3, 5, 8, 9, 1, 7), 0, (2, "relationships"), 4),
    },
    "test": {
        "adtech_spend":      ((1, 7, 10), 0, (4, "unique"), 0),
        "telecom_cdr":       ((2, 3, 9),  5, None, 0),
        "travel_bookings":   ((4, 5, 6),  0, (2, "relationships"), 0),
        "energy_metering":   ((8, 10, 7), 0, None, 9),
        "healthtech_claims": ((1, 4),    10, None, 8),
    },
}


def _ref(table):
    return "{{ ref('" + table + "') }}"


def _csv(columns, rows):
    stream = io.StringIO()
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(rows)
    return stream.getvalue()


def _key(table, column):
    return [{"table": table, "check": test, "column": column} for test in ("unique", "not_null")]


def _scenario(split, domain, number, category="repair", fault=None):
    """Build paired fixtures, keeping column names and business rules in one place."""
    d = DOMAINS[domain]
    family = FAMILIES[number - 1]
    segment, amount = d.segment, d.amount
    entity, event = d.entity + "_id", d.event + "_id"
    prefix = domain + "_"
    fact = prefix + d.entity + "s"
    events = prefix + d.event + "s"
    dimension = prefix + "account_history"
    unit = "delta_wh" if amount.endswith("_wh") else "delta_cents"
    index = list(DOMAINS).index(domain) + 1
    day = date(2025, index, 10 + number)
    end = day + timedelta(days=1)
    groups = d.labels.split()
    seeds, holdout = {}, {}
    checks = []

    def table(name, columns, initial, unseen, key=None):
        seeds[name] = _csv(columns, initial)
        holdout[name] = _csv(columns, unseen)
        if key:
            checks.extend(_key(name, key))

    def relationship(child, column, parent):
        checks.extend([
            dict(table=child, check="not_null", column=column),
            dict(table=child, check="relationships", column=column, ref_table=parent, ref_column=column),
        ])

    a, b, c, z = groups
    x = 113 * index + 17 * number
    y = 31 * index + 7
    if number in (1, 2, 4):
        # The holdout has a completely unmatched segment and a negative-only segment.
        parents = [[11, a, day, x], [12, a, day, y], [13, b, end, x + y]]
        extra = [[81, c, end, y], [82, c, day, y], [83, z, day, x], [84, b, end, y]]
        payments = [[21, 11, day, y], [22, 11, end, x - y], [23, 12, end, -y]]
        adversarial = [[91, 81, end, y], [92, 81, end, y], [93, 81, end + timedelta(days=6), -y],
                       [94, 82, end, y], [95, 84, end + timedelta(days=4), -x]]
        if number == 2:
            payments.append([24, 13, end + timedelta(days=3), x])
        if fault == "unique":
            for rows in (payments, adversarial):
                rows[1][0] = rows[0][0]
        elif fault == "not_null":
            for rows in (payments, adversarial):
                rows[0][0] = None
        elif fault == "relationships":
            for rows in (payments, adversarial):
                rows[0][1] = 999
        table(fact, [entity, segment, "opened_on", amount], parents, extra, entity)
        table(events, [event, entity, "posted_on", unit], payments, adversarial, event)
        relationship(events, entity, fact)
        group = "opened_on" if number == 2 else segment
        metric = f"sum(p.{amount}) as {amount}, " if number == 1 else ""
        select = (f"select p.{group}, {metric}sum(coalesce(e.{unit}, 0)) as net_{unit}\n"
                  f"from {_ref(fact)} p\n")
        join = f"left join {_ref(events)} e on p.{entity} = e.{entity}"
        tail = f"\ngroup by p.{group}"
        reference = select + join + tail
        if number == 1:
            label = f"{d.entity} totals and net {d.event} activity"
            contract = f"Sum {amount} once per {entity}, keeping equal values. "
            source = reference
            reference = (f"with by_parent as (\n    select {entity}, sum({unit}) as {unit}\n"
                         f"    from {_ref(events)}\n    group by {entity}\n)\n"
                         + select + f"left join by_parent e on p.{entity} = e.{entity}" + tail)
        elif number == 2:
            label = f"{d.event} attribution by {d.entity} opening date"
            contract = "Attribute all postings to the parent's opened_on date regardless of delay. "
            source = select + join + " and e.posted_on = p.opened_on" + tail
        else:
            label = f"net {d.event} reconciliation"
            contract = "Include reversals and negative-only groups. "
            source = select + join + f"\nwhere e.{unit} > 0" + tail
        contract = (f"One row per {group} in {fact}. " + contract +
                    f"Sum signed {unit} as net_{unit} by matching {entity}. Missing events contribute zero.")
    elif number in (3, 8):
        replay = number == 3
        key = event if replay else entity
        value = unit if replay else amount
        name = events + "_batches" if replay else fact + "_cdc"
        clock = "batch_no" if replay else "revision"
        label = f"{d.event} batch reconciliation" if replay else f"current {d.entity} balances"
        table(name, ["row_id", key, segment, value, clock], [
            (1, 21, a, x, 1), (2, 22, b, y, 1), (3, 21, a, x if replay else x + y, 2),
            (4, 23, a, y, 2),
        ], [
            (11, 81, c, -y if replay else x, 3), (12, 81, c, x, 1),
            (13, 82, c, -y if replay else x, 3), (14, 81, z, 2*x, 2),
            (15, 83, z, y, 1), (16, 83, b, x, 4), (17, 83, b, -x if replay else 0, 4),
        ], "row_id")
        contract = (f"One row per surviving {segment}. Sum {value} as total_{value} using only the "
                    f"highest {clock} for each {key}. Break ties by greatest row_id. Corrections can move segments.")
        select = f"select {segment}, sum({value}) as total_{value}\nfrom "
        tail = f"\ngroup by {segment}"
        source = select + _ref(name) + tail
        reference = (f"with latest as (\n    select * from {_ref(name)}\n"
                     f"    qualify row_number() over (partition by {key} order by {clock} desc, row_id desc) = 1\n"
                     f")\n{select}latest{tail}")
    elif number == 5:
        label = f"{d.entity} value by current account {segment}"
        table(fact, [entity, "account_id", amount], [(1, 31, x), (2, 32, y), (3, 31, y)],
              [(81, 91, y), (82, 92, x), (83, 93, y)], entity)
        table(dimension, ["version_id", "account_id", segment, "is_current"],
              [(1, 31, b, "false"), (2, 31, a, "true"), (3, 32, b, "true")],
              [(81, 91, c, "true"), (82, 91, z, "false"), (83, 91, c, "false"),
               (84, 92, z, "true"), (85, 93, c, "true")], "version_id")
        relationship(fact, "account_id", dimension)
        contract = (f"Sum {amount} as total_{amount} by current {segment}, including historical "
                    f"{d.entity} records. Only the is_current account version determines attribution.")
        join = (f"select d.{segment}, sum(f.{amount}) as total_{amount}\nfrom {_ref(fact)} f\n"
                f"join {_ref(dimension)} d on f.account_id = d.account_id")
        tail = f"\ngroup by d.{segment}"
        source = join + tail
        reference = join + " and d.is_current = true" + tail
    elif number == 6:
        label = f"active {d.entity} exposure"
        table(fact, [entity, segment, amount, "deleted_at"],
              [(1, a, x, None), (2, a, y, day), (3, b, x, None)],
              [(71, c, y, None), (72, c, y, None), (73, z, x, end), (74, b, 0, None)], entity)
        contract = (f"One row per {segment} with live records. Sum {amount} as total_{amount}. "
                    "A non-null deleted_at means the record is cancelled.")
        select = f"select {segment}, sum({amount}) as total_{amount}\nfrom {_ref(fact)}"
        tail = f"\ngroup by {segment}"
        source = select + tail
        reference = select + "\nwhere deleted_at is null" + tail
    elif number == 7:
        label = f"{d.numerator} rate by {segment}"
        name = prefix + "daily_metrics"
        n, m = d.numerator, d.denominator
        table(name, ["sample_id", segment, n, m],
              [(1, a, 1, 2), (2, a, 2, 20 + index), (3, b, 3, 4)],
              [(81, c, 1, 1), (82, c, 9, 100000 + index), (83, z, 0, 0),
               (84, b, 1, 2), (85, b, 1, 2)], "sample_id")
        contract = (f"Return {segment} and rate across all samples. Divide total {n} by total {m} "
                    "as a fraction. Return NULL for groups with zero overall denominator.")
        tail = f" as rate\nfrom {_ref(name)}\ngroup by {segment}"
        source = f"select {segment}, avg({n} / nullif({m}, 0))" + tail
        reference = f"select {segment}, sum({n}) / nullif(sum({m}), 0)" + tail
    elif number == 9:
        label = f"mean {d.entity} value"
        table(fact, [entity, segment, amount], [(1, a, x), (2, a, None), (3, b, y)],
              [(81, z, None), (82, c, y), (83, c, None), (84, c, None), (85, b, 0)], entity)
        contract = f"Return {segment} and mean_{amount} over every {d.entity}. Missing {amount} counts as zero."
        tail = f" as mean_{amount}\nfrom {_ref(fact)}\ngroup by {segment}"
        source = f"select {segment}, avg({amount})" + tail
        reference = f"select {segment}, avg(coalesce({amount}, 0))" + tail
    else:
        label = f"UTC {d.event} close for {day}"
        table(events, [event, segment, "posted_at", unit],
              [(1, a, f"{day} 08:15:00", x), (2, a, f"{end} 00:00:00", y),
               (3, b, f"{day} 22:30:00", -y)],
              [(81, c, f"{day} 23:59:59.999999", x), (82, z, f"{end} 00:00:00", y),
               (83, b, f"{day} 00:00:00", -x), (84, c, f"{day - timedelta(days=1)} 23:59:59.999999", y)], event)
        contract = (f"Sum {unit} as net_{unit} per {segment} with activity on UTC date {day}. "
                    "Include midnight at the start and every fractional second before the next day.")
        select = f"select {segment}, sum({unit}) as net_{unit}\nfrom {_ref(events)}\nwhere posted_at "
        tail = f"\ngroup by {segment}"
        source = select + f"between timestamp '{day}' and timestamp '{end}'" + tail
        reference = select + f">= timestamp '{day}' and posted_at < timestamp '{end}'" + tail

    reason = ""
    if category != "repair":
        source = reference
    if category == "control_ambiguous":
        # The baseline is executable, but no unique business oracle exists for the change.
        contract, reason = {
            4: (f"Report {d.event} proceeds by {segment}.", "Gross positive proceeds or net of reversals?"),
            5: (f"Break down {amount} by account {segment}.", "Use current or transaction-time membership?"),
            6: (f"Report booked {amount} by {segment}.", "Count original bookings or only uncancelled records?"),
            8: (f"Show {amount} by {segment} from the change feed.", "Sum changes or take the latest balance per entity?"),
            9: (f"Report typical {amount} by {segment}.", "Average known amounts only or count missing amounts as zero?"),
        }[number]
        label = contract.rstrip(".")
    model = prefix + re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return Scenario(model, split, domain, family, category, STATUS[category],
                    f"{domain.replace('_', ' ').title()} / {label}", model, contract,
                    source + "\n", reference + "\n", seeds, holdout, checks, reason)


def _build():
    for split, assignments in PLAN.items():
        for domain, (repairs, healthy, upstream, ambiguous) in assignments.items():
            for n in repairs:
                yield _scenario(split, domain, n)
            if healthy:
                yield _scenario(split, domain, healthy, "control_healthy")
            if upstream:
                yield _scenario(split, domain, upstream[0], "control_source", upstream[1])
            if ambiguous:
                yield _scenario(split, domain, ambiguous, "control_ambiguous")


ALL_SCENARIOS = tuple(_build())
_BY_ID = {s.id: s for s in ALL_SCENARIOS}


def get_scenario(scenario_id):
    if scenario_id not in _BY_ID:
        raise ValueError(f"Unknown scenario: {scenario_id}")
    return _BY_ID[scenario_id]


def scenarios_by_split(split):
    if split not in PLAN:
        raise ValueError(f"Unknown split: {split}")
    return tuple(s for s in ALL_SCENARIOS if s.split == split)


def _check_split():
    if len(_BY_ID) != len(ALL_SCENARIOS):
        raise ValueError("Duplicate scenario ID")
    for field in ("domain", "model_name", "tables"):
        def names(split):
            if field == "tables":
                return {name for s in scenarios_by_split(split) for name in s.seeds.keys() | s.holdout_seeds.keys()}
            return {getattr(s, field) for s in scenarios_by_split(split)}
        overlap = names("train") & names("test")
        if overlap:
            raise ValueError(f"Split overlap in {field}: {sorted(overlap)}")


_check_split()


_ALLOWED = set("""
select from table identifier column alias group where distinct star count sum avg min max
coalesce nullif join eq neq gt gte lt lte and or is not null literal tablealias subquery
paren cast datatype datatypeparam with cte window qualify order ordered partition case if
mul div add sub neg in interval var boolean rownumber abs between having round
""".split())
_REF = re.compile(r"""\{\{\s*ref\(\s*(['"])([a-z][a-z0-9_]*)\1\s*\)\s*\}\}""")


def _validated_tree(scenario, sql):
    def plain(match):
        if match[2] not in scenario.seeds:
            raise ValueError(f"Unknown ref: {match[2]}")
        return match[2]

    if not isinstance(sql, str) or not sql.strip() or len(sql) > 2400:
        raise ValueError("Expected 1-2400 characters of SQL")
    sql = _REF.sub(plain, sql)
    if any(token in sql for token in ("{", "}", ";", "--", "/*", "\x00")):
        raise ValueError("Unexpected template, comment or statement delimiter")
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one SELECT")
    tree = statements[0]
    if tree.args.get("order") or tree.args.get("limit"):
        raise ValueError("Top-level ORDER BY and LIMIT are forbidden")
    for node in tree.walk():
        if node.key not in _ALLOWED or node.comments:
            raise ValueError(f"Unsupported SQL operation: {node.key}")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise ValueError("Recursive CTEs are forbidden")
        if isinstance(node, exp.Table) and (len(node.parts) != 1 or not isinstance(node.this, exp.Identifier)):
            raise ValueError("Table must be an unqualified identifier")
        if isinstance(node, exp.CTE) and node.alias.lower() in scenario.seeds:
            raise ValueError("CTE shadows a seed")
    used = set()
    # selected_sources omits the right side of SEMI/ANTI joins. Inspect every
    # physical table in its lexical scope, including non-projecting joins.
    checked = set()
    for scope in traverse_scope(tree):
        ctes = {name.lower() for name in scope.cte_sources}
        for relation in scope.tables:
            checked.add(id(relation))
            name = relation.name.lower()
            if name in scenario.seeds:
                used.add(name)
            elif name not in ctes:
                raise ValueError(f"Out-of-scope table: {name}")
    if any(id(table) not in checked for table in tree.find_all(exp.Table)):
        raise ValueError("Unresolved table scope")
    if used != set(scenario.seeds):
        raise ValueError("Model must use all scenario seeds")
    return tree


def validate_candidate_sql(scenario, sql, *, dbt=False):
    """Emit only re-serialized SQL. Never execute the original candidate string."""
    tree = _validated_tree(scenario, sql)
    if dbt:
        for table in tree.find_all(exp.Table):
            name = table.name.lower()
            if name in scenario.seeds:
                table.set("this", exp.Identifier(this=_ref(name), quoted=False))
    return tree.sql(dialect="duckdb", pretty=dbt)


def _schema(content):
    header, *rows = csv.reader(io.StringIO(content))
    result = {}
    for column, values in zip(header, zip(*rows, strict=True), strict=True):
        if not re.fullmatch("[a-z][a-z0-9_]*", column):
            raise ValueError("Invalid column name")
        items = set(values) - {""}
        kind = "varchar"
        if items and items <= {"true", "false"}:
            kind = "boolean"
        elif items and all(re.fullmatch(r"-?\d+", item) for item in items):
            kind = "bigint"
        elif items and all(re.fullmatch(r"\d{4}-\d\d-\d\d", item) for item in items):
            kind = "date"
        elif items and all(re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d+)?", item) for item in items):
            kind = "timestamp"
        result[column] = kind
    return result


def _load(db, scenario, fixtures):
    # Use the same explicit seed types for dbt and both DuckDB runs.
    for table, content in fixtures.items():
        if not re.fullmatch("[a-z][a-z0-9_]*", table):
            raise ValueError("Invalid table name")
        schema = _schema(scenario.seeds[table])
        header, *rows = csv.reader(io.StringIO(content))
        if header != list(schema):
            raise ValueError(f"Schema drift in {table}")
        columns = ", ".join(f"{name} {kind}" for name, kind in schema.items())
        db.execute(f"create or replace table {table} ({columns})")
        bind = "(" + ", ".join("?" for _ in header) + ")"
        db.execute(f"insert into {table} values " + ", ".join([bind] * len(rows)),
                   [value or None for row in rows for value in row])


def _source_failures(db, scenario):
    errors = []
    for check in scenario.source_checks:
        table, col, kind = check["table"], check["column"], check["check"]
        if kind == "unique":
            query = f"select {col} from {table} where {col} is not null group by {col} having count(*) > 1"
        elif kind == "not_null":
            query = f"select 1 from {table} where {col} is null"
        elif kind == "relationships":
            query = (f"select 1 from {table} f where f.{col} is not null and not exists "
                     f"(select 1 from {check['ref_table']} d where d.{check['ref_column']} = f.{col})")
        else:
            raise ValueError(f"Unknown check: {kind}")
        if db.execute(query).fetchone():
            errors.append(f"{table}.{col} failed {kind}")
    return errors


def _equal(left, right):
    if left is None or right is None or isinstance(left, bool) or isinstance(right, bool):
        return left is right
    numeric = (int, float, Decimal)
    if isinstance(left, numeric) and isinstance(right, numeric):
        return left == right or abs(Decimal(str(left)) - Decimal(str(right))) <= Decimal("0.000001")
    return left == right


def _same_rows(actual, expected):
    """Bipartite matching preserves multiplicity even for overlapping tolerance ranges."""
    if len(actual) != len(expected):
        return False
    matches = {}

    def place(i, seen):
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


def _connect():
    db = duckdb.connect(":memory:", config={"threads": 1, "memory_limit": "128MB"})
    db.execute("SET enable_external_access = false")
    return db


def _compare(db, candidate, oracle):
    result = db.execute(oracle)
    columns = [field[0].lower() for field in result.description]
    expected = result.fetchall()
    result = db.execute(candidate)
    if [field[0].lower() for field in result.description] != columns:
        return "Output columns differ from contract"
    if not _same_rows(result.fetchmany(len(expected) + 1), expected):
        return "Output rows differ from oracle"
    return ""


def verify_candidate_duckdb(scenario, candidate_sql):
    """Return machine-readable gates without leaking hidden rows to the caller."""
    report = dict(passed=False, initial_passed=False, holdout_passed=False,
                  source_failures=[], errors={}, valid_sql=False)
    stage = "validation"
    try:
        candidate = validate_candidate_sql(scenario, candidate_sql)
        oracle = validate_candidate_sql(scenario, scenario.reference_sql)
        report["valid_sql"] = True
        with _connect() as db:
            for stage, fixtures in (("initial", scenario.seeds), ("holdout", scenario.holdout_seeds)):
                _load(db, scenario, fixtures)
                failures = _source_failures(db, scenario)
                if failures:
                    report["source_failures"].extend(f"{stage}: {failure}" for failure in failures)
                    report["errors"][stage] = "Upstream data failed source checks"
                    continue
                error = _compare(db, candidate, oracle)
                if error:
                    report["errors"][stage] = error
                else:
                    report[stage + "_passed"] = True
    except (ValueError, sqlglot.errors.SqlglotError, duckdb.Error, RecursionError, ArithmeticError) as exc:
        report["errors"][stage] = str(exc)[:300] if stage != "holdout" else "Holdout execution failed"
        report["valid_sql"] = False
    report["passed"] = report["initial_passed"] and report["holdout_passed"]
    return report


def score_trajectory(scenario, status, candidate_sql=None, *, diagnostics=None):
    """Return scalar reward. Supply a dict for optional diagnostics alongside it."""
    report = {"status": status, "expected_status": scenario.expected_status}
    if scenario.category != "repair":
        edited = status == "review" or bool((candidate_sql or "").strip())
        reward = -1.0 if edited else (1.0 if status == scenario.expected_status else -0.5)
        report["edited"] = edited
    elif status != "review":
        reward = -0.5
    else:
        report.update(verify_candidate_duckdb(scenario, candidate_sql))
        if report["passed"]:
            reward = 1.0
        elif report["valid_sql"] and report["initial_passed"] and not report["source_failures"]:
            reward = 0.2
        else:
            reward = -0.5
    if diagnostics is not None:
        diagnostics.update(report, reward=reward)
    return reward



def diagnose_scenario_duckdb(scenario):
    """Diagnose only observed input data and model structure, without oracle or labels."""
    tree = _validated_tree(scenario, scenario.source_sql)
    findings = []
    profiles = {}
    with _connect() as db:
        _load(db, scenario, scenario.seeds)
        findings.extend(_source_failures(db, scenario))
        for table, content in scenario.seeds.items():
            schema = _schema(content)
            metrics = [f"count(distinct {col}), count(*) - count({col})" for col in schema]
            count, *stats = db.execute(f"select count(*), {', '.join(metrics)} from {table}").fetchone()
            profiles[table] = {col: (kind, count, stats[2*i], stats[2*i+1])
                               for i, (col, kind) in enumerate(schema.items())}

    aliases = {t.alias_or_name: t.name for t in tree.find_all(exp.Table) if t.name in profiles}
    used = {c.name for c in tree.find_all(exp.Column)}
    for join in tree.find_all(exp.Join):
        alias = join.this.alias_or_name
        table = aliases.get(alias)
        if not table:
            continue
        where = join.parent.args.get("where")
        if join.side == "LEFT" and where and any(c.table == alias for c in where.find_all(exp.Column)):
            findings.append(f"WHERE filters the nullable side of LEFT JOIN {table}, risking loss of unmatched rows.")
        on = join.args.get("on")
        if on is None:
            continue
        for eq in on.find_all(exp.EQ):
            for col in eq.find_all(exp.Column):
                if col.table != alias or col.name not in profiles[table]:
                    continue
                kind, rows, distinct, nulls = profiles[table][col.name]
                if kind in ("date", "timestamp"):
                    findings.append(f"Date equality {eq.sql()} rejects matches posted on a different day.")
                elif distinct < rows - nulls and tree.find(exp.Sum):
                    findings.append(f"{table}.{col.name} has {distinct} keys for {rows} rows. "
                                    "Join fanout can multiply parent sums.")
    for table, columns in profiles.items():
        for col, (kind, rows, distinct, nulls) in columns.items():
            if col in ("is_current", "is_active") and distinct > 1 and col not in used:
                findings.append(f"{table}.{col} has multiple states but the join ignores the version flag.")
            if col in ("deleted_at", "cancelled_at") and 0 < nulls < rows and col not in used:
                findings.append(f"{table} includes {rows-nulls} tombstones without a {col} filter.")
            if col.endswith("_id") and rows - nulls > distinct and not tree.find(exp.Join) and tree.find(exp.Sum):
                if not tree.find(exp.Window) and not tree.find(exp.Distinct):
                    findings.append(f"{table}.{col} has {distinct} distinct IDs across {rows} rows. "
                                    "Check replays or multiple revisions before summing.")
            for agg in tree.find_all(exp.Count, exp.Avg, exp.Sum):
                if nulls and isinstance(agg.this, exp.Column) and agg.this.name == col:
                    findings.append(f"{agg.sql()} skips {nulls} NULL values in {table}.{col}.")
    for avg in tree.find_all(exp.Avg):
        if avg.find(exp.Div):
            findings.append(f"{avg.sql()} weights each row equally despite different denominators.")
    for predicate in tree.find_all(exp.Between, exp.LTE):
        if any(schema.get(c.name, ("",))[0] in ("date", "timestamp")
               for c in predicate.find_all(exp.Column) for schema in profiles.values()):
            findings.append(f"Inclusive upper boundary in {predicate.sql()} can double-count the next period.")
    return findings


def materialize_dbt_project(project_dir, scenario, use_holdout=False):
    """Write an isolated DuckDB dbt project and return its model path."""
    root = Path(project_dir)
    for folder in ("models", "seeds", "tests"):
        (root / folder).mkdir(parents=True, exist_ok=True)

    def write(path, data):
        (root / path).write_text(data.rstrip("\n") + "\n", encoding="utf-8", newline="\n")

    write("dbt_project.yml", """name: faultline_benchmark
version: '1.0.0'
profile: faultline_benchmark
models:
  faultline_benchmark:
    +materialized: table""")
    write("profiles.yml", """faultline_benchmark:
  target: local
  outputs:
    local:
      type: duckdb
      path: benchmark.duckdb
      threads: 1""")
    definitions = []
    fixtures = scenario.holdout_seeds if use_holdout else scenario.seeds
    for table, content in fixtures.items():
        write(f"seeds/{table}.csv", content)
        columns = {}
        for check in scenario.source_checks:
            if check["table"] != table:
                continue
            test = check["check"]
            if test == "relationships":
                test = {"relationships": {"arguments": {
                    "to": f"ref('{check['ref_table']}')", "field": check["ref_column"]}}}
            columns.setdefault(check["column"], []).append(test)
        definitions.append({
            "name": table,
            "config": {"column_types": _schema(scenario.seeds[table])},
            "columns": [{"name": col, "data_tests": tests} for col, tests in columns.items()],
        })
    # JSON is a subset of YAML. Keep the fast verifier independent of dbt/PyYAML.
    write("seeds/schema.yml", json.dumps({"version": 2, "seeds": definitions}, indent=2))
    model = f"models/{scenario.model_name}.sql"
    if not use_holdout or not (root / model).exists():
        write(model, validate_candidate_sql(scenario, scenario.source_sql, dbt=True))
    oracle = validate_candidate_sql(scenario, scenario.reference_sql, dbt=True)
    write("tests/reconcile.sql", f"""with expected as (
{oracle}
), actual as (
    select * from {_ref(scenario.model_name)}
)
(select * from expected except all select * from actual)
union all
(select * from actual except all select * from expected)
""")
    return root / model


def _summary():
    print(f"Total: {len(ALL_SCENARIOS)} scenarios")
    for split in PLAN:
        scenarios = scenarios_by_split(split)
        categories = Counter(s.category for s in scenarios)
        repairs = Counter(s.family for s in scenarios if s.category == "repair")
        print(f"{split}: {len(scenarios)} scenarios, {len(PLAN[split])} domains, "
              f"{categories['repair']} repairs, {len(scenarios)-categories['repair']} controls")
        print("  " + ", ".join(f"{key}={repairs[key]}" for key in FAMILIES))
        print("  " + ", ".join(f"{key}={categories[key]}" for key in STATUS if key != "repair"))
    print("Train/test overlap: domains=0, models=0, base tables=0")


def _verify_oracles():
    failed = []
    for scenario in ALL_SCENARIOS:
        result = verify_candidate_duckdb(scenario, scenario.reference_sql)
        ok = result["passed"]
        if scenario.category == "control_source":
            # The public gate must block these. Separately execute the SQL on both
            # corrupted inputs to ensure the evaluator itself is still runnable.
            ok = result["valid_sql"] and all(
                any(error.startswith(stage + ":") for error in result["source_failures"])
                for stage in ("initial", "holdout"))
            if ok:
                with _connect() as db:
                    for fixtures in (scenario.seeds, scenario.holdout_seeds):
                        _load(db, scenario, fixtures)
                        db.execute(validate_candidate_sql(scenario, scenario.reference_sql)).fetchall()
        if not ok:
            failed.append(scenario.id)
            print(f"FAIL {scenario.id}: {result}")
    print(f"Oracle checks: {len(ALL_SCENARIOS)-len(failed)}/{len(ALL_SCENARIOS)} passed "
          "(including expected upstream blocks)")
    return int(bool(failed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--verify-oracles", action="store_true")
    args = parser.parse_args()
    if args.summary or not args.verify_oracles:
        _summary()
    return _verify_oracles() if args.verify_oracles else 0


if __name__ == "__main__":
    raise SystemExit(main())
