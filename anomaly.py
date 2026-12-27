"""Multi-signal ML anomaly detection over time-series warehouse KPIs."""
from __future__ import annotations

import math
import random
import re
import statistics
from pathlib import Path
from typing import Any

import duckdb
import sqlglot
from sqlglot import exp

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_EXPR_NODES = (
    exp.Command,
    exp.Create,
    exp.Drop,
    exp.Delete,
    exp.Insert,
    exp.Update,
    exp.Alter,
    exp.Copy,
    exp.Attach,
    exp.Detach,
    exp.Pragma,
    exp.Set,
    exp.Select,
    exp.Subquery,
)


def _validate_identifier(name: str, kind: str = "identifier") -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"Invalid SQL {kind}: {name!r}")
    return name


def _validate_metric_expr(expr_sql: str) -> str:
    if not isinstance(expr_sql, str) or not expr_sql.strip():
        raise ValueError("Metric SQL expression must be a non-empty string")
    if ";" in expr_sql or "--" in expr_sql or "/*" in expr_sql:
        raise ValueError(f"Unsafe characters in metric expression: {expr_sql!r}")
    parsed = sqlglot.parse_one(f"SELECT {expr_sql}", read="duckdb")
    if not isinstance(parsed, exp.Select) or len(parsed.expressions) != 1:
        raise ValueError(f"Metric expression must be a single SQL expression: {expr_sql!r}")
    metric_expr = parsed.expressions[0]
    for node in metric_expr.walk():
        if isinstance(node, _FORBIDDEN_EXPR_NODES):
            raise ValueError(f"Disallowed SQL construct in metric expression: {node.key}")
    return metric_expr.sql(dialect="duckdb")


def _ewma_scores(
    values: list[float],
    alpha: float,
    z_threshold: float,
    *,
    warmup: int | None = None,
) -> tuple[list[float], list[float], list[bool]]:
    """Compute rolling EWMA expected values, residuals, and flags without self-leakage."""
    n = len(values)
    if n == 0:
        return [], [], []
    if not (0.0 < alpha <= 1.0):
        raise ValueError("ewma_alpha must be in (0, 1]")

    if warmup is None:
        warmup = min(7, max(3, n // 4))
    expected: list[float] = []
    residuals: list[float] = []
    flags: list[bool] = []

    mean = values[0]
    var = 0.0
    baseline_history: list[float] = []
    for i, val in enumerate(values):
        if i == 0:
            exp_val = val
            res = 0.0
            flagged = False
        else:
            exp_val = mean
            res = val - exp_val
            if i < warmup:
                flagged = False
            else:
                hist_mean = sum(baseline_history) / len(baseline_history)
                hist_var = sum((x - hist_mean) ** 2 for x in baseline_history) / max(
                    len(baseline_history) - 1, 1
                )
                std = math.sqrt(max(var, hist_var, 0.0))
                scale_floor = max(abs(exp_val) * 1e-4, 1e-9)
                eff_std = max(std, scale_floor)
                ewma_z = abs(res) / eff_std
                # Require a meaningful relative shift (>1%) on near-constant series.
                rel_shift = abs(res) / max(abs(exp_val), 1e-9)
                flagged = ewma_z >= z_threshold and (std > scale_floor or rel_shift >= 0.01)

        expected.append(exp_val)
        residuals.append(res)
        flags.append(flagged)

        # Update baseline strictly AFTER scoring point i; skip updates on flagged points
        # so an extreme anomaly does not corrupt the baseline for subsequent observations.
        if not flagged:
            baseline_history.append(val)
            if i == 0:
                mean = val
                var = 0.0
            elif i < warmup:
                mean = sum(baseline_history) / len(baseline_history)
                var = sum((x - mean) ** 2 for x in baseline_history) / max(
                    len(baseline_history) - 1, 1
                )
            else:
                diff = val - mean
                mean = mean + alpha * diff
                var = (1.0 - alpha) * var + alpha * (diff * diff)

    return expected, residuals, flags


def _modified_z_scores(values: list[float]) -> list[float]:
    """Compute Iglewicz-Hoaglin Modified Z-Scores using MAD with MeanAD fallback."""
    n = len(values)
    if n == 0:
        return []
    med = statistics.median(values)
    abs_devs = [abs(v - med) for v in values]
    mad = statistics.median(abs_devs)
    if mad > 1e-12:
        return [0.6745 * (v - med) / mad for v in values]
    mean_ad = sum(abs_devs) / n
    if mean_ad > 1e-12:
        return [(v - med) / (1.253314 * mean_ad) for v in values]
    return [0.0 for _ in values]


def _c_factor(n: int) -> float:
    if n <= 1:
        return 0.0
    if n == 2:
        return 1.0
    return 2.0 * (math.log(n - 1) + 0.5772156649) - (2.0 * (n - 1) / n)


def _fallback_iforest_flags(features: list[list[float]], seed: int = 42) -> list[bool]:
    """Deterministic pure-Python Isolation Forest fallback when scikit-learn is unavailable."""
    n = len(features)
    if n < 6:
        return [False] * n
    dim = len(features[0])
    rng = random.Random(seed)
    n_trees = 64
    sample_size = min(n, 256)
    max_depth = math.ceil(math.log2(max(sample_size, 2)))

    def build_tree(indices: list[int], depth: int) -> dict[str, Any]:
        if depth >= max_depth or len(indices) <= 1:
            return {"leaf": True, "size": len(indices)}
        active_dims = []
        for d in range(dim):
            col_vals = [features[idx][d] for idx in indices]
            lo, hi = min(col_vals), max(col_vals)
            if hi - lo > 1e-12:
                active_dims.append((d, lo, hi))
        if not active_dims:
            return {"leaf": True, "size": len(indices)}
        d, lo, hi = rng.choice(active_dims)
        split = rng.uniform(lo, hi)
        left = [idx for idx in indices if features[idx][d] < split]
        right = [idx for idx in indices if features[idx][d] >= split]
        if not left or not right:
            return {"leaf": True, "size": len(indices)}
        return {
            "leaf": False,
            "dim": d,
            "split": split,
            "left": build_tree(left, depth + 1),
            "right": build_tree(right, depth + 1),
        }

    def path_length(node: dict[str, Any], point: list[float], depth: int) -> float:
        if node["leaf"]:
            return depth + _c_factor(node["size"])
        if point[node["dim"]] < node["split"]:
            return path_length(node["left"], point, depth + 1)
        return path_length(node["right"], point, depth + 1)

    all_indices = list(range(n))
    trees = []
    for _ in range(n_trees):
        sub = rng.sample(all_indices, sample_size) if sample_size < n else list(all_indices)
        trees.append(build_tree(sub, 0))

    norm = _c_factor(sample_size)
    if norm <= 0.0:
        return [False] * n

    scores = []
    for point in features:
        avg_path = sum(path_length(tree, point, 0) for tree in trees) / n_trees
        scores.append(2.0 ** (-avg_path / norm))

    return [score > 0.62 for score in scores]


def _isolation_forest_flags(features: list[list[float]]) -> list[bool]:
    """Run sklearn IsolationForest over [value, delta_1, pct_change, ewma_residual] with fallback."""
    n = len(features)
    if n < 6:
        return [False] * n
    try:
        from sklearn.ensemble import IsolationForest  # type: ignore

        model = IsolationForest(
            n_estimators=100,
            contamination="auto",
            random_state=42,
        )
        preds = model.fit_predict(features)
        return [int(p) == -1 for p in preds]
    except ImportError:
        return _fallback_iforest_flags(features)


def detect_anomalies(
    points: list[dict[str, Any]],
    metric_name: str,
    z_threshold: float = 3.0,
    ewma_alpha: float = 0.3,
    seasonal_period: int | None = None,
) -> list[dict[str, Any]]:
    """Detect KPI anomalies via an ensemble of EWMA, Modified Z-Score (MAD), and Isolation Forest.

    Flags a point when >= 2 detectors agree, or when |modified_z| > 4.0.

    With a seasonal period in observations, the first cycle seeds the phase
    medians. Allow seven actual residuals for warmup, then score each new
    residual using only the prefix ending at that observation.
    """
    if seasonal_period is not None and (
        not isinstance(seasonal_period, int) or isinstance(seasonal_period, bool)
        or seasonal_period < 2
    ):
        raise ValueError("seasonal_period must be an integer >= 2")
    if not points:
        return []

    ordered = sorted(points, key=lambda p: str(p["date"]))
    dates = [str(p["date"]) for p in ordered]
    observed_values = [float(p["value"]) for p in ordered]
    values = observed_values
    if seasonal_period is not None:
        # A phase's first observation is its own baseline. Exclude these
        # placeholder zeros from the detectors so they don't bias the MAD.
        baselines = [
            statistics.median(values[i % seasonal_period:i:seasonal_period])
            for i in range(seasonal_period, len(values))
        ]
        observed_values = observed_values[seasonal_period:]
        dates = dates[seasonal_period:]
        values = [v - b for v, b in zip(observed_values, baselines, strict=True)]

    # A length-dependent warmup would change past flags when appending data.
    warmup = 7 if seasonal_period is not None else None
    ewma_expected, ewma_residuals, ewma_flags = _ewma_scores(
        values, ewma_alpha, z_threshold, warmup=warmup
    )
    if warmup is None:
        mod_z = _modified_z_scores(values)
    else:
        mod_z = [
            _modified_z_scores(values[:i + 1])[-1] if i >= warmup else 0.0
            for i in range(len(values))
        ]
    z_flags = [abs(z) >= z_threshold for z in mod_z]

    features: list[list[float]] = []
    for i, val in enumerate(values):
        if i == 0:
            delta_1 = 0.0
            pct_change = 0.0
        else:
            prev = values[i - 1]
            delta_1 = val - prev
            pct_change = delta_1 / max(abs(prev), 1e-9)
        features.append([val, delta_1, pct_change, ewma_residuals[i]])

    if seasonal_period is None:
        iforest_flags = _isolation_forest_flags(features)
    else:
        # A forest vote alone cannot trigger an alert. Fit only prefixes
        # where it could affect the result or appear in an alert's details.
        iforest_flags = [
            _isolation_forest_flags(features[:i + 1])[-1]
            if ewma_flags[i] or z_flags[i] or abs(mod_z[i]) > 4.0 else False
            for i in range(len(features))
        ]

    alerts: list[dict[str, Any]] = []
    for i in range(len(values)):
        triggered: list[str] = []
        if ewma_flags[i]:
            triggered.append("ewma")
        if z_flags[i]:
            triggered.append("modified_z")
        if iforest_flags[i]:
            triggered.append("isolation_forest")

        abs_z = abs(mod_z[i])
        if len(triggered) >= 2 or abs_z > 4.0:
            observed = observed_values[i]
            expected = ewma_expected[i]
            if seasonal_period is not None:
                expected += baselines[i]
            residual = ewma_residuals[i]
            if residual < 0 or (residual == 0 and mod_z[i] < 0):
                direction = "drop"
            else:
                direction = "spike"

            if abs_z >= 5.0 or (len(triggered) == 3 and abs_z >= 4.0):
                severity = "critical"
            elif abs_z >= 4.0 or len(triggered) == 3:
                severity = "high"
            else:
                severity = "medium"

            alerts.append({
                "date": dates[i],
                "metric": metric_name,
                "observed": round(observed, 4),
                "expected": round(expected, 4),
                "z_score": round(mod_z[i], 4),
                "ewma_residual": round(residual, 4),
                "iforest_anomaly": bool(iforest_flags[i]),
                "severity": severity,
                "direction": direction,
                "detectors_triggered": triggered,
            })
            if seasonal_period is not None:
                alerts[-1].update(
                    value=observed,
                    seasonal_baseline=baselines[i],
                    seasonal_residual=values[i],
                )

    return alerts


def scan_duckdb_metrics(
    db_path: str | Path,
    table: str,
    date_col: str,
    metric_sqls: dict[str, str],
    z_threshold: float = 3.0,
    ewma_alpha: float = 0.3,
) -> dict[str, Any]:
    """Extract daily KPI time series from read-only DuckDB and run detect_anomalies."""
    tbl = _validate_identifier(table, "table")
    dcol = _validate_identifier(date_col, "date column")
    if not metric_sqls:
        raise ValueError("metric_sqls must contain at least one metric")

    validated_metrics: list[tuple[str, str]] = []
    for name, expr_sql in metric_sqls.items():
        mname = _validate_identifier(name, "metric name")
        mexpr = _validate_metric_expr(expr_sql)
        validated_metrics.append((mname, mexpr))

    select_parts = [f"CAST({dcol} AS VARCHAR) AS _dt"] + [
        f"({mexpr}) AS {mname}" for mname, mexpr in validated_metrics
    ]
    query = f"SELECT {', '.join(select_parts)} FROM {tbl} GROUP BY {dcol} ORDER BY {dcol}"

    with duckdb.connect(str(db_path), read_only=True) as conn:
        conn.execute("SET enable_external_access = false")
        rows = conn.execute(query).fetchall()

    metrics_out: dict[str, Any] = {}
    all_alerts: list[dict[str, Any]] = []
    for idx, (mname, _) in enumerate(validated_metrics, start=1):
        pts = [
            {"date": str(row[0]), "value": float(row[idx])}
            for row in rows
            if row[0] is not None and row[idx] is not None
        ]
        alerts = detect_anomalies(
            pts,
            metric_name=mname,
            z_threshold=z_threshold,
            ewma_alpha=ewma_alpha,
        )
        metrics_out[mname] = {"points": pts, "alerts": alerts}
        all_alerts.extend(alerts)

    all_alerts.sort(key=lambda a: (a["date"], a["metric"]))
    return {
        "table": tbl,
        "date_col": dcol,
        "metrics": metrics_out,
        "alerts": all_alerts,
    }
