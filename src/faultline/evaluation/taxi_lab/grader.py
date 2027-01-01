"""Run a small allowlisted SQL dialect against a local, fixed-schema data mart."""
import math
import duckdb
import sqlglot
from sqlglot import exp
from faultline.evaluation.taxi_lab.fetch import CACHE

COLUMNS = "vendor pickup dropoff passengers miles payment fare tip total_amount".split()
ALLOWED = set("""select from table identifier column alias group where distinct star count
    sum avg min max abs round nullif coalesce cast datatype case if paren literal null
    gt gte lt lte eq neq is not between in and or mul div add sub neg""".split())


def validated(sql):
    if len(sql) > 800:
        raise ValueError("Query exceeds 800 characters")
    statements = sqlglot.parse(sql, read="duckdb")
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one SELECT")
    tree = statements[0]
    for node in tree.walk():
        if node.key not in ALLOWED:
            raise ValueError(f"Unsupported operation: {node.key}")
        if isinstance(node, exp.Column) and node.name.lower() not in COLUMNS:
            raise ValueError(f"Unknown column: {node.name}")
        node.comments = None
    if sum(1 for _ in tree.find_all(exp.Select)) != 1:
        raise ValueError("Nested SELECT not supported")
    tables = list(tree.find_all(exp.Table))
    if len(tables) != 1 or tables[0].name.lower() != "trips" or len(tables[0].parts) != 1:
        raise ValueError("Use only FROM trips")
    if len(tree.expressions) != 2 or not tree.args.get("group"):
        raise ValueError("Expected group key and one metric")
    return tree.sql(dialect="duckdb")


class Warehouse:
    def __init__(self, month):
        self.db = duckdb.connect(config={"threads": 4, "memory_limit": "1GB"})
        self.db.execute("""CREATE TABLE trips AS
            SELECT VendorID AS vendor, PULocationID AS pickup, DOLocationID AS dropoff,
                   passenger_count AS passengers, trip_distance AS miles, payment_type AS payment,
                   fare_amount AS fare, tip_amount AS tip, total_amount
            FROM read_parquet(?)""", [str(CACHE / f"{month}.parquet")])
        self.db.execute("SET enable_external_access = false")
        self.rows = self.db.execute("SELECT COUNT(*) FROM trips").fetchone()[0]

    def query(self, sql):
        rows = self.db.execute(validated(sql)).fetchmany(501)
        if len(rows) > 500 or len(dict(rows)) != len(rows):
            raise ValueError("Expected one row per group with at most 500 groups")
        return dict(rows)


def grade(warehouse, sql, expected):
    try:
        actual = warehouse.query(sql)
        errors = []
        for key in sorted(expected.keys() | actual.keys(), key=str):
            a, b = actual.get(key), expected.get(key)
            if a is None or b is None or not math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-7):
                errors.append(f"key {key}: got {a}, expected {b}")
        if errors:
            return False, f"{len(errors)} mismatched groups. " + " | ".join(errors[:2])
        return True, f"All {len(expected)} groups match"
    except (ValueError, TypeError, sqlglot.errors.SqlglotError, duckdb.Error) as exc:
        return False, str(exc)[:240]
