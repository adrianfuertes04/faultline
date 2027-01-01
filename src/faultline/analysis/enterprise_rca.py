"""Localize enterprise dbt failures against a healthy build of the same input batch."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import tempfile
import time

import duckdb

from faultline.analysis import rca
from faultline.evaluation import warehouse_scale


# Used only for scoring, never as input to localization.
EXPECTED = {
    "healthy": (None, "no_change"),
    "int_payment_fanout": ("int_order_payments", "repair"),
    "scd2_missing_current": ("int_customer_current", "repair"),
    "incremental_watermark_drift": ("int_daily_incremental_events", "repair"),
    "mart_margin_unweighted": ("mart_margin_analytics", "repair"),
    "upstream_pk_corruption": ("raw_orders", "block_upstream"),
}


def _read_dag(project, returncode):
    dag = rca.parse_dbt_dag(project)
    target = project / "target"
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))
    for result in results["results"]:
        if result["status"] == "error":
            raise RuntimeError(f"{result['unique_id']}: {result['message']}")

    # parse_dbt_dag includes seeds but omits dbt sources. Some dbt versions
    # omit attached_node for source tests. Only infer from dependencies when
    # there is no model subject (reconciliations also read raw controls).
    for test in dag["tests"].values():
        meta = manifest["nodes"][test["unique_id"]]
        source = manifest["sources"].get(meta.get("attached_node"))
        if not source and not test["subject_nodes"]:
            raw = [manifest["sources"][uid] for uid in meta["depends_on"]["nodes"]
                   if uid in manifest["sources"]]
            if len(raw) == 1:
                source = raw[0]
        if source:
            test["source"] = source["name"]

    statuses = {t["status"] for t in dag["tests"].values()}
    if not statuses or not statuses <= {"pass", "fail", "warn", "skipped"}:
        raise RuntimeError(f"Incomplete dbt test results: {statuses}")
    if bool(returncode) != ("fail" in statuses):
        raise RuntimeError(f"Unexpected dbt exit {returncode} for test statuses {statuses}")
    execution = {node["exec_status"] for node in dag["nodes"]}
    if not execution <= {"success", "skipped"} or (
        "skipped" in execution | statuses and "fail" not in statuses
    ):
        raise RuntimeError(f"Incomplete dbt build: {execution}, {statuses}")
    return dag


def localize_dag(dag, diverges):
    """Walk failed test subjects upstream, probing relations in parse_dbt_dag order."""
    nodes = {node["name"]: node for node in dag["nodes"]}
    failing = sorted(name for name, test in dag["tests"].items()
                     if test["status"] in {"fail", "warn"})
    sources = {node["name"] for node in nodes.values() if node["status"] == "source_corrupted"}
    subjects = set()
    for name in failing:
        test = dag["tests"][name]
        if "source" in test:
            sources.add(test["source"])
        subjects.update(test["subject_nodes"])
    if sources:
        return min(sources), "block_upstream", failing
    if not failing:
        return None, "no_change", failing

    scope = set()
    pending = list(subjects)
    while pending:
        name = pending.pop()
        if name not in scope:
            scope.add(name)
            pending.extend(nodes[name]["depends_on"])

    # The parser orders parents before children, even when a fault adds a join.
    for name, node in nodes.items():
        if name in scope and node["status"] != "skipped" and diverges(name):
            return name, "repair", failing
    # A test can detect a contract violation even without a row-level delta.
    for name in nodes:
        if name in subjects:
            return name, "repair", failing
    raise RuntimeError(f"No dbt test subject found for {failing}")


def _localize_build(db, project, dag, *, baseline):
    """Keep the healthy relations in memory while switching isolated lab databases."""
    path = (project / "lab.duckdb").as_posix().replace("'", "''")
    db.execute(f"attach '{path}' as lab (read_only)")
    try:
        if baseline:
            for node in dag["nodes"]:
                if node["exec_status"] == "success":
                    name = node["name"]
                    db.execute(f'create table main."{name}" as from lab.main."{name}"')

        def diverges(name):
            # Compare multisets in both directions so duplicates, missing rows
            # and changed values count, while physical ordering does not.
            return db.execute(f"""
                (from lab.main."{name}" except all from main."{name}")
                union all
                (from main."{name}" except all from lab.main."{name}")
                limit 1
            """).fetchone() is not None

        return localize_dag(dag, diverges)
    finally:
        db.execute("detach lab")


def evaluate_enterprise_rca(orders=5000):
    """Measure all injectable faults. raw_rows counts the batch before injection."""
    cases = []
    with duckdb.connect() as db:
        for fault in ("healthy", *warehouse_scale.FAULTS):
            start = time.perf_counter()
            with tempfile.TemporaryDirectory(prefix="enterprise_rca_") as tmp:
                project = shutil.copytree(
                    warehouse_scale.PROJECT, Path(tmp) / "project",
                    ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
                )
                counts = warehouse_scale.generate_warehouse_data(project / "lab.duckdb", orders)
                if fault != "healthy":
                    warehouse_scale.inject_fault(project, fault)
                build = rca.run_dbt_build(project)
                dag = _read_dag(project, build.returncode)
                models = {n["name"] for n in dag["nodes"] if n["resource_type"] == "model"}
                if fault == "healthy":
                    baseline_models, baseline_counts = models, counts
                elif models != baseline_models or counts != baseline_counts:
                    raise RuntimeError(f"Inconsistent benchmark inputs for {fault}")
                culprit, action, failing = _localize_build(db, project, dag, baseline=fault == "healthy")

            expected_culprit, expected_action = EXPECTED[fault]
            cases.append({
                "fault": fault,
                "expected_culprit": expected_culprit,
                "actual_culprit": culprit,
                "expected_action": expected_action,
                "actual_action": action,
                "correct": (culprit, action) == (expected_culprit, expected_action),
                "failing_tests": failing,
                "elapsed_ms": round((time.perf_counter() - start) * 1000),
            })

    correct = sum(case["correct"] for case in cases)
    return {
        "total_cases": len(cases),
        "correct": correct,
        "accuracy": correct / len(cases),
        "models_count": len(baseline_models),
        "orders": baseline_counts["raw_orders"],
        "raw_rows": sum(baseline_counts.values()),
        "cases": cases,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=5000)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.orders < 1:
        parser.error("--orders must be positive")
    if not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")
    report = evaluate_enterprise_rca(args.orders)
    output = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output, encoding="utf-8", newline="\n")
    else:
        print(output, end="")


if __name__ == "__main__":
    main()
