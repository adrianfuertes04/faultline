"""Replay Faultline on NYC TLC daily KPIs, with six independent ETL failures.

Run without arguments for offline scoring. To refresh the recorded aggregates:
python -m faultline.evaluation.nyc_drift --from-parquet --out examples/nyc-drift-benchmark.json

The original detectors use retrospective scoring. The seasonal ensemble
scores only the prefix through each day. Latency counts flagged calendar days.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path
from statistics import mean
from typing import Any

import duckdb

from faultline.analysis import anomaly
from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT
RECORDING = ROOT / "examples" / "nyc-drift-benchmark.json"
START, END = date(2024, 1, 1), date(2024, 3, 1)
DATES = [(START + timedelta(days=i)).isoformat() for i in range((END - START).days)]
HOLIDAYS = {
    "2024-01-01": "New Year's Day",
    "2024-01-15": "Martin Luther King Jr. Day",
    "2024-02-19": "Presidents' Day",
}
SINGLE_DETECTORS = ("ewma_only", "mad_only", "isolation_forest_only")
DETECTORS = ("ensemble", *SINGLE_DETECTORS, "seasonal_ensemble")
SEASONAL_PERIOD = 7
THRESHOLD, ALPHA = 3.0, 0.3
KPIS = {
    "trips": "count(*)",
    "total_revenue_usd": "sum(total_amount::decimal(18,2))",
    "avg_fare_usd": "avg(fare_amount::decimal(18,2))",
    "tip_rate": ("sum(tip_amount::decimal(18,2)) filter (where fare_amount > 0) / "
                 "sum(fare_amount::decimal(18,2)) filter (where fare_amount > 0)"),
    "zero_distance_rate": "countif(trip_distance = 0) / count(*)",
}
INCIDENTS = (
    {
        "id": "join_inflation", "dates": ["2024-02-07"],
        "metrics": ["total_revenue_usd"], "factor": 1.35,
        "cause": "Joining receipts to payment events on trip_id before SUM(total_amount) "
                 "counts receipts representing 35% of revenue twice.",
    },
    {
        "id": "dropped_late_partition", "dates": ["2024-02-21"],
        "metrics": ["trips"], "factor": 0.72,
        "cause": "The trip counter filters ingest_date = pickup_date and misses a "
                 "partition containing 28% of trips loaded the following morning.",
    },
    {
        "id": "utc_boundary_shift", "dates": ["2024-01-24", "2024-01-25"],
        "metrics": ["trips", "total_revenue_usd"], "transfer_fraction": 0.22,
        "cause": "One partition groups by DATE(pickup_utc) instead of New York date. "
                 "Model the 19:00-24:00 local slice as 22% of Jan 24 trips and "
                 "revenue transferred to Jan 25.",
    },
    {
        "id": "null_fare_coercion", "dates": ["2024-02-22"],
        "metrics": ["avg_fare_usd"], "factor": 0.70,
        "cause": "A schema rename makes 30% of fare values NULL. AVG(COALESCE(fare_amount, 0)) "
                 "retains their rows in the denominator, assuming representative fares.",
    },
    {
        "id": "duplicate_batch_replay", "dates": ["2024-01-31"],
        "metrics": ["trips"], "factor": 1.18,
        "cause": "A retry uses INSERT INTO instead of MERGE on batch_id, counting "
                 "an 18% slice twice in the trip count rollup.",
    },
    {
        "id": "fare_scale_corruption", "dates": ["2024-02-27"],
        "metrics": ["avg_fare_usd"], "factor": 10.0,
        "cause": "The fare staging job divides fare_cents by 10 instead of 100. "
                 "Values remain numeric and pass type and non-null checks.",
    },
)


def extract_series() -> tuple[list[dict], dict]:
    """Use SELECT-only Parquet relations in memory, with an exact file allowlist."""
    paths = [str(ROOT / ".cache" / f"{month}.parquet") for month in (1, 2)]
    window = f"tpep_pickup_datetime >= '{START}' AND tpep_pickup_datetime < '{END}'"
    with duckdb.connect() as conn:
        conn.execute("SET allowed_paths = ?", [paths])
        conn.execute("SET enable_external_access = false")
        counts = {}
        for month, path in enumerate(paths, 1):
            raw, kept = conn.read_parquet(path).aggregate(f"count(*), countif({window})").fetchone()
            counts[f"2024-{month:02}"] = {"raw_rows": raw, "filtered_rows": kept}
        expressions = ", ".join(f"{sql} AS {name}" for name, sql in KPIS.items())
        rows = (conn.read_parquet(paths).filter(window)
                .aggregate(f"tpep_pickup_datetime::DATE AS day, {expressions}")
                .order("day").fetchall())
    series = [
        {"date": day.isoformat(), "trips": trips, "total_revenue_usd": float(revenue),
         "avg_fare_usd": fare, "tip_rate": tips, "zero_distance_rate": zeros}
        for day, trips, revenue, fare, tips, zeros in rows
    ]
    return series, counts


def inject_incident(series: list[dict], incident: dict) -> list[dict]:
    """Perturb only the target rollup, rounding counts to trips and money to cents."""
    result = [row.copy() for row in series]
    by_day = {row["date"]: row for row in result}
    first = by_day[incident["dates"][0]]
    for metric in incident["metrics"]:
        digits = None if metric == "trips" else 2
        if "transfer_fraction" in incident:
            second = by_day[incident["dates"][1]]
            moved = round(first[metric] * incident["transfer_fraction"], digits)
            first[metric] = round(first[metric] - moved, digits)
            second[metric] = round(second[metric] + moved, digits)
        else:
            value = first[metric] * incident["factor"]
            first[metric] = value if metric == "avg_fare_usd" else round(value, digits)
    return result


def detect(series: list[dict], metric: str) -> dict[str, set[str]]:
    """Match anomaly.detect_anomalies features, including single-vote outliers."""
    points = [{"date": row["date"], "value": row[metric]} for row in series]
    alerts = anomaly.detect_anomalies(points, metric, THRESHOLD, ALPHA)
    seasonal = anomaly.detect_anomalies(
        points, metric, THRESHOLD, ALPHA, seasonal_period=SEASONAL_PERIOD
    )
    values = [float(p["value"]) for p in points]
    _, residuals, ewma = anomaly._ewma_scores(values, ALPHA, THRESHOLD)
    mad = [abs(z) >= THRESHOLD for z in anomaly._modified_z_scores(values)]
    features = []
    for i, value in enumerate(values):
        previous = values[i - 1] if i else value
        delta = value - previous
        features.append([value, delta, delta / max(abs(previous), 1e-9), residuals[i]])
    forest = anomaly._isolation_forest_flags(features)
    flags = {
        "ensemble": {a["date"] for a in alerts},
        "seasonal_ensemble": {a["date"] for a in seasonal},
    }
    for name, votes in zip(SINGLE_DETECTORS, (ewma, mad, forest), strict=True):
        flags[name] = {p["date"] for p, vote in zip(points, votes, strict=True) if vote}
    return flags


def score(runs: list[tuple[list[str], set[str]]]) -> dict:
    """Pool day counts across independent runs. Each run has at most one incident."""
    tp = fp = fn = tn = 0
    latencies = []
    for dates, alerts in runs:
        labels = set(dates)
        hits = labels & alerts
        tp += len(hits)
        fp += len(alerts - labels)
        fn += len(labels - alerts)
        tn += len(DATES) - len(labels | alerts)
        if hits:
            latencies.append((date.fromisoformat(min(hits)) - date.fromisoformat(dates[0])).days)
    return {
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": tp / (tp + fp) if tp + fp else 0.0,
        "recall": tp / (tp + fn) if tp + fn else 0.0,
        "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0,
        "false_positive_rate": fp / (fp + tn),
        "mean_detection_latency_days": mean(latencies) if latencies else None,
    }


def run_benchmark(*, from_parquet: bool = False) -> dict[str, Any]:
    if from_parquet:
        series, counts = extract_series()
    else:
        recorded = json.loads(RECORDING.read_text(encoding="utf-8"))
        series, counts = recorded["series"], recorded["source"]["files"]
    raw = sum(c["raw_rows"] for c in counts.values())
    kept = sum(c["filtered_rows"] for c in counts.values())
    if [row["date"] for row in series] != DATES or sum(row["trips"] for row in series) != kept:
        raise ValueError("Incomplete daily NYC TLC series or mismatched filtered row count")
    try:
        from sklearn.ensemble import IsolationForest  # noqa: F401
    except ImportError:
        backend = "pure_python_fallback"
    else:
        backend = "sklearn"

    controls = {metric: detect(series, metric) for metric in KPIS}
    groups = {
        "holidays": set(HOLIDAYS),
        "ordinary_weekdays": {d for d in DATES if date.fromisoformat(d).weekday() < 5} - HOLIDAYS.keys(),
        "weekends": {d for d in DATES if date.fromisoformat(d).weekday() >= 5},
    }
    baseline = {}
    for detector in DETECTORS:
        alerts = set().union(*(flags[detector] for flags in controls.values()))
        baseline[detector] = {
            **score([([], alerts)]),
            "calendar": {name: {"days": len(days), "alert_dates": sorted(days & alerts)}
                         for name, days in groups.items()},
        }

    runs = {name: [] for name in DETECTORS}
    incidents = []
    for incident in INCIDENTS:
        modified = inject_incident(series, incident)
        results = [detect(modified, metric) for metric in incident["metrics"]]
        alert_dates = {}
        for detector in DETECTORS:
            alerts = set().union(*(flags[detector] for flags in results))
            runs[detector].append((incident["dates"], alerts))
            alert_dates[detector] = sorted(alerts)
        incidents.append({**incident, "alert_dates": alert_dates})
    return {
        "source": {
            "dataset": "NYC TLC Yellow Taxi Trip Records", "files": counts,
            "raw_rows": raw, "filtered_rows": kept, "excluded_rows": raw - kept,
            "pickup_start_inclusive": START.isoformat(), "pickup_end_exclusive": END.isoformat(),
            "metric_sql": KPIS,
        },
        "isolation_forest_backend": backend,
        "method": {
            "z_threshold": THRESHOLD, "ewma_alpha": ALPHA,
            "seasonal_period": SEASONAL_PERIOD,
            "seasonal_ensemble": "Subtract the median of all prior observations on the same "
                                 "weekday. The first week seeds the baseline, the next seven "
                                 "residuals warm up the detectors. Score through each day only. "
                                 "All 60 days count, including warmup.",
            "incident_days": "Six independent 60-day replays. Monitor each incident's affected "
                             "KPIs throughout its replay. Any alert on those KPIs counts once per day.",
            "baseline": "All five KPIs on 60 unmodified days. Any alert counts once per day. "
                        "Assume no pipeline faults, including holidays.",
            "latency": "Retrospective days to first flag within each detected incident, "
                       "averaged over detected incidents only. Null when none detected.",
            "zero_division": "Undefined precision, recall and F1 are reported as zero.",
        },
        "holidays": HOLIDAYS,
        "incident_days": {name: score(results) for name, results in runs.items()},
        "baseline": baseline,
        "incidents": incidents,
        "series": series,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-parquet", action="store_true", help="Extract both cached TLC files")
    parser.add_argument("--out", type=Path, help="Write the complete replayable JSON report")
    args = parser.parse_args()
    report = run_benchmark(from_parquet=args.from_parquet)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n",
                            encoding="utf-8", newline="\n")
    print(json.dumps({key: report[key] for key in ("source", "isolation_forest_backend",
                                                   "incident_days", "baseline")}, indent=2))


if __name__ == "__main__":
    main()
