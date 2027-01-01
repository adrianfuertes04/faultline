"""Continuous micro-batch drift monitor wired to online seasonal anomaly detection, RCA, and PR generation."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import tempfile
from typing import Any, Callable

import duckdb

from faultline.analysis import anomaly
from faultline.analysis import enterprise_rca
from faultline.repair import enterprise as enterprise_repair
from faultline.evaluation import warehouse_scale
from faultline.paths import REPO_ROOT

MONITORED_METRICS = ("order_count", "revenue_cents", "paid_cents", "refund_rate")
DEFAULT_RECORDING = REPO_ROOT / "examples" / "drift-monitor-run.json"

# Weekday seasonality (~28% lower on Sat/Sun) with small deterministic jitter.
DEFAULT_INCIDENTS: dict[int, dict[str, Any]] = {
    15: {
        "kind": "sql_bug",
        "fault": "int_payment_fanout",
        "metric": "paid_cents",
        "factor": 1.65,
        "summary": "Payment-to-item join fanout inflated paid_cents by 65%.",
    },
    18: {
        "kind": "upstream_corruption",
        "fault": "upstream_pk_corruption",
        "metric": "revenue_cents",
        "factor": 1.35,
        "summary": "Duplicate raw_orders batch inflated revenue_cents by 35%.",
    },
}


def generate_microbatch_series(
    days: int = 21,
    start_date: str = "2025-01-01",
    incidents: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Generate consecutive daily warehouse KPI micro-batches with weekly seasonality."""
    if days < 1:
        raise ValueError("days must be positive")
    start = date.fromisoformat(start_date)
    schedule = DEFAULT_INCIDENTS if incidents is None else incidents
    rows: list[dict[str, Any]] = []
    for idx in range(days):
        cur = start + timedelta(days=idx)
        weekday = cur.weekday()
        seasonal = 0.72 if weekday >= 5 else 1.0
        # Deterministic smooth variation within +/- 1.5%
        jitter = 1.0 + 0.012 * math.sin(idx * 1.37) + 0.003 * math.cos(idx * 2.11)
        order_count = int(round(5000 * seasonal * jitter))
        revenue_cents = int(round(order_count * 25_400 * (1.0 + 0.006 * math.cos(idx * 0.91))))
        paid_cents = int(round(revenue_cents * (0.945 + 0.004 * math.sin(idx * 0.73))))
        refund_rate = round(0.025 + 0.0012 * math.sin(idx * 1.13), 5)

        row: dict[str, Any] = {
            "day_index": idx + 1,
            "date": cur.isoformat(),
            "weekday": weekday,
            "order_count": order_count,
            "revenue_cents": revenue_cents,
            "paid_cents": paid_cents,
            "refund_rate": refund_rate,
            "injected_incident": None,
        }
        if idx in schedule:
            spec = dict(schedule[idx])
            metric = spec["metric"]
            factor = float(spec["factor"])
            row[metric] = round(row[metric] * factor, 5 if metric == "refund_rate" else 0)
            if metric in ("order_count", "revenue_cents", "paid_cents"):
                row[metric] = int(row[metric])
            row["injected_incident"] = spec
        rows.append(row)
    return rows


def _strip_local_paths(obj: Any) -> Any:
    if isinstance(obj, str):
        return re.sub(r"[A-Za-z]:[\\/][^\s\"'`,;)]+", "<local-path>", obj)
    if isinstance(obj, list):
        return [_strip_local_paths(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _strip_local_paths(v) for k, v in obj.items()}
    return obj


class ContinuousDriftMonitor:
    """Stateful micro-batch monitor using strictly prefix-only seasonal anomaly detection.

    Previously quarantined incident dates keep their raw record in the DuckDB ledger,
    while using the prior clean same-weekday median in subsequent baseline windows so
    modulo-7 seasonal alignment stays intact without incident poisoning.
    """

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        metrics: tuple[str, ...] = MONITORED_METRICS,
        z_threshold: float = 3.0,
        ewma_alpha: float = 0.3,
        seasonal_period: int = 7,
        remediation_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> None:
        self.metrics = metrics
        self.z_threshold = z_threshold
        self.ewma_alpha = ewma_alpha
        self.seasonal_period = seasonal_period
        self.remediation_fn = remediation_fn
        self._conn = duckdb.connect(str(db_path) if db_path else ":memory:")
        self._conn.execute(
            """
            create table if not exists daily_kpis (
                day_index integer,
                dt varchar primary key,
                weekday integer,
                order_count bigint,
                revenue_cents bigint,
                paid_cents bigint,
                refund_rate double,
                quarantined boolean
            )
            """
        )
        self._clean_series: dict[str, list[dict[str, Any]]] = {m: [] for m in metrics}
        self._weekday_history: dict[str, dict[int, list[float]]] = {
            m: {wd: [] for wd in range(7)} for m in metrics
        }
        self.ledger: list[dict[str, Any]] = []
        self.incidents: list[dict[str, Any]] = []

    def close(self) -> None:
        self._conn.close()

    def _baseline_value(self, metric: str, weekday: int, fallback: float) -> float:
        hist = self._weekday_history[metric][weekday]
        return float(statistics.median(hist)) if hist else fallback

    def ingest_day(self, batch: dict[str, Any]) -> dict[str, Any]:
        dt = str(batch["date"])
        weekday = int(batch["weekday"])
        self._conn.execute(
            """
            insert into daily_kpis (day_index, dt, weekday, order_count, revenue_cents, paid_cents, refund_rate, quarantined)
            values (?, ?, ?, ?, ?, ?, ?, false)
            """,
            [
                int(batch["day_index"]),
                dt,
                weekday,
                int(batch["order_count"]),
                int(batch["revenue_cents"]),
                int(batch["paid_cents"]),
                float(batch["refund_rate"]),
            ],
        )

        # Prefix-only scoring: score current raw observation appended to prior clean/imputed series.
        today_alerts: list[dict[str, Any]] = []
        for metric in self.metrics:
            raw_val = float(batch[metric])
            prefix = [*self._clean_series[metric], {"date": dt, "value": raw_val}]
            alerts = anomaly.detect_anomalies(
                prefix,
                metric_name=metric,
                z_threshold=self.z_threshold,
                ewma_alpha=self.ewma_alpha,
                seasonal_period=self.seasonal_period,
            )
            for alert in alerts:
                if alert["date"] == dt:
                    today_alerts.append(alert)

        triggered = bool(today_alerts)
        entry: dict[str, Any] = {
            "day_index": int(batch["day_index"]),
            "date": dt,
            "weekday": weekday,
            "order_count": int(batch["order_count"]),
            "revenue_cents": int(batch["revenue_cents"]),
            "paid_cents": int(batch["paid_cents"]),
            "refund_rate": float(batch["refund_rate"]),
            "alert_fired": triggered,
            "alerts": today_alerts,
            "rca_triggered": False,
            "action": "monitor_ok",
            "culprit_node": None,
            "llm_calls": 0,
            "worktree_opened": False,
            "false_edit": False,
        }

        if triggered:
            self._conn.execute("update daily_kpis set quarantined = true where dt = ?", [dt])
            # Preserve modulo-7 alignment by substituting prior same-weekday clean median.
            for metric in self.metrics:
                imputed = self._baseline_value(metric, weekday, float(batch[metric]))
                self._clean_series[metric].append({"date": dt, "value": imputed})

            if self.remediation_fn is not None:
                rem = self.remediation_fn(batch, today_alerts)
                status = rem.get("status", "failed")
                if status == "review":
                    action = "pr_ready"
                elif status == "blocked":
                    action = "blocked_upstream"
                elif status == "no_change":
                    action = "no_change"
                else:
                    action = "escalated"
                entry.update({
                    "rca_triggered": True,
                    "action": action,
                    "status": status,
                    "culprit_node": rem.get("culprit_node"),
                    "llm_calls": int(rem.get("llm_calls") or 0),
                    "worktree_opened": bool(rem.get("worktree_opened")),
                    "false_edit": bool(rem.get("false_edit")),
                    "primary_passed": bool(rem.get("primary_passed")),
                    "holdout_passed": bool(rem.get("holdout_passed")),
                })
                self.incidents.append({
                    "day_index": entry["day_index"],
                    "date": dt,
                    "trigger_metrics": [a["metric"] for a in today_alerts],
                    "alerts": today_alerts,
                    "fault": rem.get("fault"),
                    "action": action,
                    "status": status,
                    "culprit_node": rem.get("culprit_node"),
                    "recommended_action": rem.get("recommended_action"),
                    "llm_calls": entry["llm_calls"],
                    "worktree_opened": entry["worktree_opened"],
                    "false_edit": entry["false_edit"],
                    "primary_passed": entry["primary_passed"],
                    "holdout_passed": entry["holdout_passed"],
                    "after": rem.get("after") or {},
                    "holdout": rem.get("holdout") or {},
                    "git_diff": rem.get("git_diff") or "",
                    "pr_body": rem.get("pr_body") or "",
                    "telemetry": rem.get("telemetry") or {},
                    "error": rem.get("error"),
                })
        else:
            for metric in self.metrics:
                val = float(batch[metric])
                self._clean_series[metric].append({"date": dt, "value": val})
                self._weekday_history[metric][weekday].append(val)

        self.ledger.append(entry)
        return entry


def _build_default_remediation(
    *,
    orders: int,
    max_attempts: int,
    propose_fn_factory: Callable[[], Callable[[dict[str, Any]], Any]],
    model_label: str,
    baseline_db: Path,
    work_root: Path,
) -> Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]]:
    def remediate(batch: dict[str, Any], _alerts: list[dict[str, Any]]) -> dict[str, Any]:
        spec = batch.get("injected_incident") or {}
        fault = spec.get("fault", "healthy")
        repo_dir = work_root / f"day_{batch['day_index']}_{fault}"
        enterprise_repair.init_enterprise_git_repo(repo_dir, fault=fault)

        def _db_setup(db_path: Path, f: str = fault) -> None:
            warehouse_scale.generate_warehouse_data(db_path, orders, holdout=False, seed=42)
            if f == "upstream_pk_corruption":
                with duckdb.connect(str(db_path)) as conn:
                    conn.execute(
                        "insert into raw_orders select * from raw_orders order by order_id limit 1"
                    )

        return enterprise_repair.run_enterprise_repair(
            repo_dir,
            orders=orders,
            seed=42,
            db_setup_fn=_db_setup,
            baseline_db_path=baseline_db,
            propose_fn=propose_fn_factory(),
            max_attempts=max_attempts,
            dry_run=True,
            model_label=model_label,
            fault_label=fault,
        )

    return remediate


def run_drift_monitor_demo(
    *,
    days: int = 21,
    orders: int = 5000,
    max_attempts: int = 3,
    model_key: str | None = None,
    adapter: str | None = None,
    qlora: bool = False,
    propose_fn: Callable[[dict[str, Any]], Any] | None = None,
    incidents: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the 21-day continuous drift -> auto-RCA -> worktree repair -> PR pipeline."""
    schedule = DEFAULT_INCIDENTS if incidents is None else incidents
    stream = generate_microbatch_series(days=days, incidents=schedule)
    expected_dates = {stream[i]["date"] for i in schedule if 0 <= i < len(stream)}

    cleanup = None
    model_label = "Provided callback"
    if propose_fn is not None:
        propose_factory = lambda: propose_fn
    elif model_key:
        from faultline.evaluation.runner import load_model_with_adapter

        generate, meta, cleanup = load_model_with_adapter(model_key, adapter, qlora=qlora)
        model_label = (
            f"Faultline 3B · 4-bit QLoRA+GRPO"
            if model_key == "qwen-3b" and adapter and qlora
            else meta.get("label") or model_key
        )
        propose_factory = lambda gen=generate: enterprise_repair.make_model_proposer(gen)
    else:
        raise ValueError("Provide either propose_fn or model_key")

    try:
        with tempfile.TemporaryDirectory(prefix="faultline_mon_") as tmp:
            work_root = Path(tmp)
            baseline_proj = work_root / "baseline"
            shutil.copytree(
                warehouse_scale.PROJECT,
                baseline_proj,
                ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
            )
            warehouse_scale.generate_warehouse_data(baseline_proj / "lab.duckdb", orders, holdout=False, seed=42)
            b_res = enterprise_repair._run_dbt_build(baseline_proj, full_refresh=True)
            b_dag = enterprise_rca._read_dag(baseline_proj, b_res.returncode)
            b_ok, b_pass, b_total = enterprise_repair._checks_passed(b_dag)
            if b_res.returncode or not b_ok:
                raise RuntimeError(f"Baseline failed: {b_pass}/{b_total}")

            remediate = _build_default_remediation(
                orders=orders,
                max_attempts=max_attempts,
                propose_fn_factory=propose_factory,
                model_label=model_label,
                baseline_db=baseline_proj / "lab.duckdb",
                work_root=work_root,
            )
            monitor = ContinuousDriftMonitor(remediation_fn=remediate)
            try:
                for batch in stream:
                    monitor.ingest_day(batch)
                ledger = monitor.ledger
                inc_out = monitor.incidents
            finally:
                monitor.close()
    finally:
        if cleanup is not None:
            cleanup()

    alert_dates = {e["date"] for e in ledger if e["alert_fired"]}
    summary = {
        "days_monitored": len(ledger),
        "alerts_fired": len(alert_dates),
        "expected_incident_days": len(expected_dates),
        "true_positive_days": len(alert_dates & expected_dates),
        "false_alert_days": len(alert_dates - expected_dates),
        "rca_triggered": sum(e["rca_triggered"] for e in ledger),
        "repairs_verified": sum(e["action"] == "pr_ready" for e in ledger),
        "upstream_blocked": sum(e["action"] == "blocked_upstream" for e in ledger),
        "escalated": sum(e["action"] == "escalated" for e in ledger),
        "total_llm_calls": sum(e["llm_calls"] for e in ledger),
        "worktrees_opened": sum(e["worktree_opened"] for e in ledger),
        "false_edits": sum(e["false_edit"] for e in ledger),
        "orders": orders,
        "model_label": model_label,
        "adapter": str(adapter).replace("\\", "/") if adapter else None,
        "qlora": bool(qlora),
    }
    return _strip_local_paths({
        "hardware": "NVIDIA GeForce RTX 4070 Laptop GPU (8 GB VRAM)" if model_key else "callback",
        "seasonal_period": 7,
        "z_threshold": 3.0,
        "ewma_alpha": 0.3,
        "metrics_monitored": list(MONITORED_METRICS),
        "summary": summary,
        "ledger": ledger,
        "incidents": inc_out,
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=5000)
    parser.add_argument("--days", type=int, default=21)
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--model", default="qwen-3b")
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--qlora", action="store_true")
    parser.add_argument("--offline", action="store_true", help="Print recorded drift-monitor-run.json summary")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    if args.offline:
        data = json.loads(DEFAULT_RECORDING.read_text(encoding="utf-8"))
        print(json.dumps(data["summary"], indent=2))
        return 0

    if args.orders < 1 or args.days < 1:
        parser.error("--orders and --days must be positive")
    if not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")

    report = run_drift_monitor_demo(
        days=args.days,
        orders=args.orders,
        max_attempts=args.max_attempts,
        model_key=args.model,
        adapter=str(args.adapter) if args.adapter else None,
        qlora=args.qlora,
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(report["summary"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
