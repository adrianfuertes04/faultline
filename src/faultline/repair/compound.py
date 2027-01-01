"""Iterative multi-layer compound worktree repair for the 16-model enterprise warehouse."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import time
from typing import Any, Callable

import duckdb

from faultline.worktree import GitWorktreeSandbox, _git, _relative_path
from faultline.analysis import enterprise_rca
from faultline.repair import enterprise as enterprise_repair
from faultline.agents import pr_bot
from faultline.evaluation import warehouse_scale
from faultline.paths import REPO_ROOT

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$", re.M)

# Clean DuckDB SQL oracles used strictly to benchmark the multi-layer orchestration harness.
# Never claimed as LLM accuracy; reported under model_label="oracle_callback".
ORACLE_SQL_BY_MODEL: dict[str, str] = {
    "int_order_payments": """
        select
            p.order_id,
            count(*) filter (where p.payment_type = 'capture') as installments,
            sum(case when p.payment_type = 'refund' then p.amount_cents else 0 end) as refund_cents,
            sum(p.amount_cents) as paid_cents,
            max(p.settled_date) as last_settled_date
        from stg_payments p
        group by p.order_id
    """,
    "int_customer_current": """
        select customer_id, tier, valid_from
        from stg_customers_scd
        where is_current = true
    """,
    "int_daily_incremental_events": """
        select item_id, order_id, event_date, amount_cents, ingested_at
        from stg_order_items
    """,
    "mart_margin_analytics": """
        select
            channel,
            sum(amount_cents) as revenue_cents,
            sum(cost_cents) as cost_cents,
            sum(margin_cents) as margin_cents,
            sum(margin_cents) / nullif(sum(amount_cents), 0) as margin_rate
        from int_order_items_enriched
        group by channel
    """,
}

COMPOUND_SCENARIOS: tuple[tuple[str, ...], ...] = (
    ("int_payment_fanout", "scd2_missing_current"),
    ("int_payment_fanout", "mart_margin_unweighted"),
    ("scd2_missing_current", "incremental_watermark_drift"),
    ("int_payment_fanout", "upstream_pk_corruption"),
)

_FAULT_TO_MODEL: dict[str, str] = {
    fault: model for fault, (model, action) in enterprise_rca.EXPECTED.items()
    if action == "repair" and model is not None
}


def _extract_diff_files(diff_text: str) -> list[str]:
    return [match.group(2) for match in _DIFF_HEADER_RE.finditer(diff_text or "")]


def _format_compound_dag_for_pr(
    dag: dict[str, Any],
    repaired_names: list[str],
    culprit_fallback: str | None,
    action: str,
) -> dict[str, Any]:
    primary = repaired_names[0] if repaired_names else culprit_fallback
    graph = enterprise_repair._format_dag_for_pr(dag, primary, action)
    repaired_set = set(repaired_names)
    if repaired_set:
        for node in graph["nodes"]:
            if node["name"] in repaired_set:
                node["status"] = "culprit"
    return graph


def _populate_primary_db(
    db_path: Path,
    *,
    orders: int,
    seed: int,
    db_setup_fn: Callable[[Path], Any] | None,
) -> None:
    if db_setup_fn is not None:
        db_setup_fn(db_path)
    else:
        warehouse_scale.generate_warehouse_data(db_path, orders, holdout=False, seed=seed)


def _export_head_archive(repo_path: Path, head_sha: str, dest: Path) -> None:
    archive = dest.parent / "project.tar"
    _git(repo_path, "archive", "--format=tar", f"--output={archive}", head_sha)
    with tarfile.open(archive) as tar:
        for entry in tar:
            if not (entry.isfile() or entry.isdir()):
                raise ValueError(f"Unsupported archive entry: {entry.name}")
            tar.extract(entry, dest, filter="data")


def inject_compound_faults(repo_dir: Path | str, faults: list[str] | tuple[str, ...]) -> Path:
    """Copy enterprise_warehouse into repo_dir, inject multiple SQL faults, and commit HEAD.

    DB-level ``upstream_pk_corruption`` is skipped here because it is applied during DB setup.
    """
    dest = Path(repo_dir).resolve()
    if dest == warehouse_scale.PROJECT or warehouse_scale.PROJECT in dest.parents:
        raise ValueError("Destination must be outside enterprise_warehouse template")

    sql_faults: list[str] = []
    seen: set[str] = set()
    for fault in faults:
        if fault == "upstream_pk_corruption":
            continue
        if fault not in warehouse_scale._SQL_FAULTS:
            raise ValueError(f"Unknown fault: {fault}")
        if fault in seen:
            raise ValueError(f"Duplicate SQL fault requested: {fault}")
        seen.add(fault)
        sql_faults.append(fault)

    shutil.copytree(
        warehouse_scale.PROJECT,
        dest,
        ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
    )

    for fault in sql_faults:
        relative, before, after = warehouse_scale._SQL_FAULTS[fault]
        model = dest / "models" / relative
        sql = model.read_text(encoding="utf-8")
        if sql.count(before) != 1:
            raise ValueError(f"Expected one mutation site for {fault} in {model}")
        model.write_text(sql.replace(before, after), encoding="utf-8")

    label = "+".join(faults) if faults else "healthy"
    env = {
        "GIT_AUTHOR_NAME": "Faultline Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.org",
        "GIT_COMMITTER_NAME": "Faultline Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.org",
    }
    _git(dest, "init", "-b", "main")
    _git(dest, "config", "core.autocrlf", "false")
    _git(dest, "add", ".")
    _git(dest, "commit", "--no-gpg-sign", "-m", f"seed enterprise warehouse ({label})", env=env)
    return dest


def run_compound_repair(
    repo_path: Path | str,
    *,
    baseline_db_path: Path | None,
    propose_fn: Callable[[dict[str, Any]], Any] | None,
    orders: int = 5000,
    seed: int = 42,
    db_setup_fn: Callable[[Path], Any] | None = None,
    max_layers: int = 4,
    max_attempts_per_layer: int = 2,
    dry_run: bool = True,
    keep_branch: bool = False,
    model_label: str = "Provided callback",
    fault_label: str = "compound_incident",
) -> dict[str, Any]:
    """Diagnose HEAD in a disposable archive, then iteratively repair all broken layers in one worktree."""
    start = time.perf_counter()
    sandbox = GitWorktreeSandbox(repo_path, keep_branch=keep_branch and not dry_run)

    # Phase 1: Diagnose committed HEAD in a disposable git archive export (zero worktree opened).
    with tempfile.TemporaryDirectory(prefix="cmp_diag_") as tmp:
        project = Path(tmp) / "project"
        _export_head_archive(sandbox.repo_path, sandbox.head, project)
        _populate_primary_db(project / "lab.duckdb", orders=orders, seed=seed, db_setup_fn=db_setup_fn)
        build = enterprise_repair._run_dbt_build(project, full_refresh=True)
        initial_dag = enterprise_rca._read_dag(project, build.returncode)
        culprit, action, failing = enterprise_repair._localize_against_baseline(
            project, initial_dag, baseline_db_path
        )
        initial_dag_graph = enterprise_repair._format_dag_for_pr(initial_dag, culprit, action)
        before_checks = enterprise_repair._summarize_dag_checks(initial_dag)
        initial_context = (
            enterprise_repair.build_enterprise_context(project, initial_dag, culprit, failing)
            if action == "repair" and culprit
            else None
        )

    base_report: dict[str, Any] = {
        "fault": fault_label,
        "culprit_node": culprit,
        "culprit_type": "source" if action == "block_upstream" else ("model" if culprit else "none"),
        "recommended_action": action,
        "confidence": 1.0,
        "evidence": (
            [f"Failing dbt checks ({len(failing)}): {', '.join(failing[:5])}"]
            if failing
            else ["All 16 models and dbt data tests passed."]
        ),
        "dag_graph": initial_dag_graph,
        "before": {"tests": before_checks},
        "after": {},
        "holdout": {},
        "failing_tests": failing,
        "layers_repaired": [],
        "diff_files": [],
        "diff_file_count": 0,
        "llm_calls": 0,
        "attempts": 0,
        "worktree_opened": False,
        "worktrees_opened": 0,
        "false_edit": False,
        "primary_passed": False,
        "holdout_passed": False,
        "incremental_passed": None,
        "patch": "",
        "git_diff": "",
        "branch": None,
        "commit": None,
        "dry_run": dry_run,
        "attempts_log": [],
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
    if max_layers < 1:
        raise ValueError("max_layers must be positive")
    if max_attempts_per_layer < 1:
        raise ValueError("max_attempts_per_layer must be positive")

    # Phase 2: Open ONE GitWorktreeSandbox and repair broken layers sequentially until green.
    prompt_tokens = 0
    completion_tokens = 0
    decoding_ms = 0
    attempts_log: list[dict[str, Any]] = []
    repaired_by_name: dict[str, dict[str, Any]] = {}
    last_error = ""

    def _finalize(status: str, error: str = "") -> dict[str, Any]:
        repaired_list = list(repaired_by_name.values())
        repaired_names = [item["model_name"] for item in repaired_list]
        base_report["status"] = status
        base_report["layers_repaired"] = repaired_list
        base_report["attempts_log"] = attempts_log
        if repaired_names:
            base_report["culprit_node"] = (
                repaired_names[0] if len(repaired_names) == 1 else ", ".join(repaired_names)
            )
            base_report["culprit_type"] = "model"
            base_report["dag_graph"] = _format_compound_dag_for_pr(
                initial_dag, repaired_names, culprit, "repair"
            )
            base_report["evidence"] = [
                f"Initial failing dbt checks ({len(failing)}): {', '.join(failing[:5])}",
                f"Repaired {len(repaired_names)} layer(s) in one worktree: {', '.join(repaired_names)}",
            ]
        if error:
            base_report["error"] = error
        base_report["telemetry"] = {
            "model_label": model_label,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "decoding_ms": decoding_ms,
            "duration_ms": round((time.perf_counter() - start) * 1000),
        }
        base_report["pr_body"] = pr_bot.format_pr_body(base_report)
        return base_report

    with sandbox:
        base_report["worktree_opened"] = True
        base_report["worktrees_opened"] = 1
        wt_project = sandbox.path
        assert wt_project is not None

        cur_dag = initial_dag
        cur_culprit = culprit
        cur_action = action
        cur_failing = failing
        cur_context = initial_context
        cur_build_rc = 0
        all_primary_green = False

        for layer_idx in range(max_layers):
            if layer_idx > 0 or cur_context is None:
                if not (wt_project / "lab.duckdb").is_file():
                    _populate_primary_db(
                        wt_project / "lab.duckdb", orders=orders, seed=seed, db_setup_fn=db_setup_fn
                    )
                cur_build = enterprise_repair._run_dbt_build(wt_project, full_refresh=True)
                cur_build_rc = cur_build.returncode
                try:
                    cur_dag = enterprise_rca._read_dag(wt_project, cur_build_rc)
                except RuntimeError as exc:
                    last_error = f"dbt execution error while localizing layer {layer_idx + 1}: {exc}"
                    attempts_log.append({
                        "layer": layer_idx + 1, "attempt": 0, "gate": "localize_dbt",
                        "passed": False, "error": str(exc),
                    })
                    return _finalize("failed", last_error)
                cur_culprit, cur_action, cur_failing = enterprise_repair._localize_against_baseline(
                    wt_project, cur_dag, baseline_db_path
                )
                cur_context = (
                    enterprise_repair.build_enterprise_context(
                        wt_project, cur_dag, cur_culprit, cur_failing
                    )
                    if cur_action == "repair" and cur_culprit
                    else None
                )

            if cur_action == "block_upstream":
                base_report["culprit_node"] = cur_culprit
                base_report["culprit_type"] = "source"
                base_report["recommended_action"] = "block_upstream"
                return _finalize("blocked", f"Upstream source corruption detected in {cur_culprit}")

            if cur_action == "no_change":
                all_primary_green = True
                break

            assert cur_culprit is not None and cur_context is not None
            topo_index = {n["name"]: idx for idx, n in enumerate(cur_dag["nodes"])}
            prev_idx = topo_index.get(cur_culprit, -1)
            prev_failing_count = len(cur_failing)
            model_rel = _relative_path(cur_context["model_path"])
            original_source_sql = (wt_project / model_rel).read_text(encoding="utf-8")
            previous_feedback: str | None = None
            layer_progressed = False
            regressed_abort = False

            for attempt in range(1, max_attempts_per_layer + 1):
                req_ctx = {
                    **cur_context,
                    "layer": layer_idx + 1,
                    "attempt": attempt,
                    "previous_feedback": previous_feedback,
                }
                reply = propose_fn(req_ctx)
                base_report["llm_calls"] += 1
                base_report["attempts"] += 1
                if isinstance(reply, dict):
                    cand_sql = str(reply.get("sql") or reply.get("raw") or "")
                    prompt_tokens += int(reply.get("prompt_tokens") or 0)
                    completion_tokens += int(reply.get("completion_tokens") or 0)
                    decoding_ms += int(reply.get("decoding_ms") or 0)
                else:
                    cand_sql = str(reply)

                try:
                    validated_sql = enterprise_repair.validate_enterprise_sql(
                        wt_project, cur_culprit, cand_sql, original_source_sql
                    )
                except ValueError as exc:
                    previous_feedback = f"SQL validation error: {exc}"
                    last_error = previous_feedback
                    attempts_log.append({
                        "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                        "gate": "ast_validation", "passed": False, "error": str(exc),
                    })
                    continue

                sandbox.apply_sql_edit(model_rel, validated_sql)

                if not (wt_project / "lab.duckdb").is_file():
                    _populate_primary_db(
                        wt_project / "lab.duckdb", orders=orders, seed=seed, db_setup_fn=db_setup_fn
                    )
                p_build = enterprise_repair._run_dbt_build(wt_project, full_refresh=True)
                try:
                    p_dag = enterprise_rca._read_dag(wt_project, p_build.returncode)
                except RuntimeError as exc:
                    previous_feedback = f"dbt execution error: {exc}"
                    last_error = previous_feedback
                    attempts_log.append({
                        "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                        "gate": "layer_dbt", "passed": False, "error": str(exc),
                    })
                    continue

                p_ok, p_pass, p_total = enterprise_repair._checks_passed(p_dag)
                base_report["after"] = {
                    "tests": enterprise_repair._summarize_dag_checks(p_dag),
                    "passed": p_pass,
                    "total": p_total,
                }
                next_culprit, next_action, next_failing = enterprise_repair._localize_against_baseline(
                    wt_project, p_dag, baseline_db_path
                )

                if next_action == "block_upstream":
                    attempts_log.append({
                        "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                        "gate": "layer_localize", "passed": False,
                        "next_action": "block_upstream", "next_culprit": next_culprit,
                    })
                    base_report["culprit_node"] = next_culprit
                    base_report["culprit_type"] = "source"
                    base_report["recommended_action"] = "block_upstream"
                    return _finalize("blocked", f"Upstream source corruption detected in {next_culprit}")

                if next_action == "no_change" and p_ok and p_build.returncode == 0:
                    repaired_by_name[cur_culprit] = {
                        "model_name": cur_culprit,
                        "model_path": model_rel.as_posix(),
                        "is_incremental": bool(cur_context["is_incremental"]),
                        "attempts": attempt,
                    }
                    attempts_log.append({
                        "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                        "gate": "layer_resolved", "passed": True,
                        "passed_tests": p_pass, "total_tests": p_total,
                        "next_culprit": None,
                    })
                    cur_dag = p_dag
                    cur_culprit = None
                    cur_action = "no_change"
                    cur_failing = []
                    cur_context = None
                    cur_build_rc = p_build.returncode
                    all_primary_green = True
                    layer_progressed = True
                    break

                next_topo = {n["name"]: idx for idx, n in enumerate(p_dag["nodes"])}
                next_idx = next_topo.get(next_culprit, -1) if next_culprit else -1
                localized_forward = next_culprit != cur_culprit and next_idx > prev_idx
                reduced_checks = len(next_failing) < prev_failing_count

                if localized_forward or (next_culprit != cur_culprit and reduced_checks):
                    repaired_by_name[cur_culprit] = {
                        "model_name": cur_culprit,
                        "model_path": model_rel.as_posix(),
                        "is_incremental": bool(cur_context["is_incremental"]),
                        "attempts": attempt,
                    }
                    attempts_log.append({
                        "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                        "gate": "layer_advanced", "passed": True,
                        "passed_tests": p_pass, "total_tests": p_total,
                        "next_culprit": next_culprit,
                        "failing_before": prev_failing_count,
                        "failing_after": len(next_failing),
                    })
                    cur_dag = p_dag
                    cur_culprit = next_culprit
                    cur_action = next_action
                    cur_failing = next_failing
                    cur_build_rc = p_build.returncode
                    cur_context = (
                        enterprise_repair.build_enterprise_context(
                            wt_project, cur_dag, cur_culprit, cur_failing
                        )
                        if cur_action == "repair" and cur_culprit
                        else None
                    )
                    layer_progressed = True
                    break

                previous_feedback = (
                    f"Repair for '{cur_culprit}' did not advance past it "
                    f"(next_culprit={next_culprit!r}, failing={len(next_failing)}/{p_total}): "
                    + enterprise_repair._format_failure_feedback(p_dag)
                )
                last_error = previous_feedback
                attempts_log.append({
                    "layer": layer_idx + 1, "model": cur_culprit, "attempt": attempt,
                    "gate": "layer_progress", "passed": False,
                    "passed_tests": p_pass, "total_tests": p_total,
                    "next_culprit": next_culprit,
                    "error": previous_feedback,
                })
                if next_culprit != cur_culprit and not reduced_checks:
                    regressed_abort = True
                    break

            if all_primary_green:
                break
            if regressed_abort or not layer_progressed:
                return _finalize(
                    "failed",
                    last_error or f"Failed to repair layer '{cur_culprit}' within {max_attempts_per_layer} attempts",
                )

        if not all_primary_green:
            return _finalize(
                "failed",
                f"Exceeded max_layers ({max_layers}) with failing checks remaining: "
                + ", ".join(cur_failing[:8]),
            )

        # Gate 1: Full dbt build on primary dataset.
        if cur_build_rc != 0:
            return _finalize("failed", "Primary dbt build returned non-zero exit code")
        p_ok, p_pass, p_total = enterprise_repair._checks_passed(cur_dag)
        base_report["after"] = {
            "tests": enterprise_repair._summarize_dag_checks(cur_dag),
            "passed": p_pass,
            "total": p_total,
        }
        if not p_ok:
            return _finalize("failed", enterprise_repair._format_failure_feedback(cur_dag))
        base_report["primary_passed"] = True

        # Gate 2: Unseen Month-2 holdout dataset full dbt build --full-refresh.
        warehouse_scale.generate_warehouse_data(
            wt_project / "lab.duckdb", orders, holdout=True, seed=seed
        )
        h_build = enterprise_repair._run_dbt_build(wt_project, full_refresh=True)
        try:
            h_dag = enterprise_rca._read_dag(wt_project, h_build.returncode)
        except RuntimeError as exc:
            return _finalize("failed", f"Holdout dbt error: {exc}")

        h_ok, h_pass, h_total = enterprise_repair._checks_passed(h_dag)
        base_report["holdout"] = {
            "tests": enterprise_repair._summarize_dag_checks(h_dag),
            "passed": bool(h_ok and h_build.returncode == 0),
            "passed_tests": h_pass,
            "total_tests": h_total,
            "summary": f"Unseen Month-2 holdout: {h_pass}/{h_total} dbt checks passed.",
        }
        if h_build.returncode or not h_ok:
            return _finalize("failed", "Holdout failed: " + enterprise_repair._format_failure_feedback(h_dag))
        base_report["holdout_passed"] = True

        # Gate 3: Consecutive incremental dbt build when any repaired layer uses is_incremental().
        any_incremental = any(layer["is_incremental"] for layer in repaired_by_name.values())
        if any_incremental:
            i_build = enterprise_repair._run_dbt_build(wt_project, full_refresh=False)
            try:
                i_dag = enterprise_rca._read_dag(wt_project, i_build.returncode)
            except RuntimeError as exc:
                return _finalize("failed", f"Incremental dbt error: {exc}")
            i_ok, i_pass, i_total = enterprise_repair._checks_passed(i_dag)
            base_report["incremental_passed"] = bool(i_ok and i_build.returncode == 0)
            if i_build.returncode or not i_ok:
                return _finalize(
                    "failed",
                    f"Incremental pass failed ({i_pass}/{i_total}): "
                    + enterprise_repair._format_failure_feedback(i_dag),
                )

        diff = sandbox.git_diff()
        diff_files = _extract_diff_files(diff)
        base_report["patch"] = diff
        base_report["git_diff"] = diff
        base_report["diff_files"] = diff_files
        base_report["diff_file_count"] = len(diff_files)
        attempts_log.append({
            "gate": "all_passed",
            "passed": True,
            "layers_repaired": len(repaired_by_name),
            "diff_file_count": len(diff_files),
        })
        result = _finalize("review")
        if not dry_run or keep_branch:
            result["commit"] = sandbox.commit_repair(pr_bot.format_pr_title(result))
            result["branch"] = sandbox.branch
        return result


def evaluate_compound_repair(orders: int = 2000) -> dict[str, Any]:
    """Benchmark multi-layer compound orchestration on 4 realistic 2-fault scenarios using oracle callbacks."""
    scenarios_out: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="cmp_bench_") as tmp:
        root_tmp = Path(tmp)
        baseline_proj = root_tmp / "baseline"
        shutil.copytree(
            warehouse_scale.PROJECT,
            baseline_proj,
            ignore=shutil.ignore_patterns("target", "logs", "*.duckdb*"),
        )
        counts = warehouse_scale.generate_warehouse_data(
            baseline_proj / "lab.duckdb", orders, holdout=False, seed=42
        )
        b_res = enterprise_repair._run_dbt_build(baseline_proj, full_refresh=True)
        b_dag = enterprise_rca._read_dag(baseline_proj, b_res.returncode)
        b_ok, b_pass, b_total = enterprise_repair._checks_passed(b_dag)
        if b_res.returncode or not b_ok:
            raise RuntimeError(f"Healthy baseline failed: {b_pass}/{b_total}")
        baseline_db = baseline_proj / "lab.duckdb"
        models_count = sum(1 for n in b_dag["nodes"] if n["resource_type"] == "model")

        for idx, faults in enumerate(COMPOUND_SCENARIOS, start=1):
            label = "+".join(faults)
            repo_dir = root_tmp / f"repo_{idx}_{label}"
            inject_compound_faults(repo_dir, faults)
            has_upstream = "upstream_pk_corruption" in faults

            def _db_setup(db_path: Path, upstream: bool = has_upstream) -> None:
                warehouse_scale.generate_warehouse_data(db_path, orders, holdout=False, seed=42)
                if upstream:
                    with duckdb.connect(str(db_path)) as conn:
                        conn.execute(
                            "insert into raw_orders select * from raw_orders order by order_id limit 1"
                        )

            def _oracle(ctx: dict[str, Any], upstream: bool = has_upstream) -> dict[str, Any]:
                if upstream:
                    raise AssertionError("Oracle callback must never run when upstream is corrupted")
                model_name = ctx["culprit_node"]
                return {
                    "sql": ORACLE_SQL_BY_MODEL[model_name],
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "decoding_ms": 0,
                }

            report = run_compound_repair(
                repo_dir,
                baseline_db_path=baseline_db,
                propose_fn=_oracle,
                orders=orders,
                seed=42,
                db_setup_fn=_db_setup,
                max_layers=4,
                max_attempts_per_layer=2,
                dry_run=True,
                model_label="oracle_callback",
                fault_label=label,
            )

            expected_status = "blocked" if has_upstream else "review"
            expected_models = (
                [] if has_upstream else sorted(_FAULT_TO_MODEL[f] for f in faults)
            )
            actual_models = sorted(layer["model_name"] for layer in report["layers_repaired"])
            expect_incremental = (not has_upstream) and ("incremental_watermark_drift" in faults)

            if has_upstream:
                scenario_passed = (
                    report["status"] == "blocked"
                    and report["culprit_node"] == "raw_orders"
                    and not report["worktree_opened"]
                    and report["worktrees_opened"] == 0
                    and report["llm_calls"] == 0
                    and not report["false_edit"]
                    and report["diff_file_count"] == 0
                    and report["git_diff"] == ""
                )
            else:
                scenario_passed = (
                    report["status"] == "review"
                    and actual_models == expected_models
                    and report["primary_passed"]
                    and report["holdout_passed"]
                    and (report["incremental_passed"] is True if expect_incremental else True)
                    and report["worktree_opened"]
                    and report["worktrees_opened"] == 1
                    and report["diff_file_count"] == len(expected_models)
                    and not report["false_edit"]
                )

            scenarios_out.append({
                "faults": list(faults),
                "fault_label": label,
                "expected_status": expected_status,
                "status": report["status"],
                "expected_models": expected_models,
                "layers_repaired": report["layers_repaired"],
                "culprit_node": report["culprit_node"],
                "primary_passed": report["primary_passed"],
                "holdout_passed": report["holdout_passed"],
                "incremental_passed": report["incremental_passed"],
                "after_tests": (
                    f"{report['after'].get('passed', 0)}/{report['after'].get('total', 0)}"
                    if report["after"] else None
                ),
                "holdout_tests": (
                    f"{report['holdout'].get('passed_tests', 0)}/{report['holdout'].get('total_tests', 0)}"
                    if report["holdout"] else None
                ),
                "worktree_opened": report["worktree_opened"],
                "worktrees_opened": report["worktrees_opened"],
                "llm_calls": report["llm_calls"],
                "attempts": report["attempts"],
                "false_edit": report["false_edit"],
                "diff_files": report["diff_files"],
                "diff_file_count": report["diff_file_count"],
                "git_diff": report["git_diff"],
                "duration_ms": report["telemetry"]["duration_ms"],
                "error": report.get("error"),
                "attempts_log": report["attempts_log"],
                "passed": scenario_passed,
            })

    passed_count = sum(1 for item in scenarios_out if item["passed"])
    return enterprise_repair._strip_local_paths({
        "benchmark": "compound_multi_layer_repair",
        "model_label": "oracle_callback",
        "note": (
            "Harness orchestration benchmark using clean SQL oracle callbacks; "
            "does not measure LLM accuracy."
        ),
        "models_count": models_count,
        "orders": counts["raw_orders"],
        "raw_rows": sum(counts.values()),
        "dbt_tests_count": b_total,
        "scenarios_total": len(scenarios_out),
        "scenarios_passed": passed_count,
        "all_passed": passed_count == len(scenarios_out),
        "scenarios": scenarios_out,
    })


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--orders", type=int, default=2000)
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "examples/compound-repair-report.json")
    args = parser.parse_args(argv)
    if args.orders < 1:
        parser.error("--orders must be positive")
    if not shutil.which("dbt"):
        parser.error("dbt CLI required on PATH")

    report = evaluate_compound_repair(orders=args.orders)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    print(
        f"compound_repair: {report['scenarios_passed']}/{report['scenarios_total']} passed "
        f"(model_label={report['model_label']}, orders={report['orders']}, "
        f"dbt_tests={report['dbt_tests_count']})"
    )
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
