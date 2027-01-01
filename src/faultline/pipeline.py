"""Diagnose committed dbt projects and prepare verified repairs for review."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile

from .worktree import GitWorktreeSandbox, _git, _relative_path


def _diagnose(repo, subdir, target_model, target_column, anomaly_config):
    from faultline.analysis import rca

    # dbt creates a database, logs and target artifacts even for a healthy project.
    # Export just the committed project, without creating any Git refs or checkout.
    with tempfile.TemporaryDirectory(prefix="faultline_rca_") as tmp:
        project = Path(tmp) / "project"
        archive = Path(tmp) / "project.tar"
        tree = repo.head if subdir == Path(".") else f"{repo.head}:{subdir.as_posix()}"
        _git(repo.repo_path, "archive", "--format=tar", f"--output={archive}", tree)
        with tarfile.open(archive) as source:
            for entry in source:
                if not (entry.isfile() or entry.isdir()):
                    raise ValueError(f"Unsupported project entry: {entry.name}")
                source.extract(entry, project, filter="data")
        if not (project / "dbt_project.yml").is_file():
            raise ValueError(f"No committed dbt_project.yml in {subdir}")
        build = rca.run_dbt_build(project)
        scan = None
        if anomaly_config is not None:
            from faultline.analysis import anomaly

            config = {"db_path": project / "lab.duckdb", **anomaly_config}
            scan = anomaly.scan_duckdb_metrics(**config)
        diagnosis = rca.localize_root_cause(project, target_model=target_model, target_column=target_column)
        if not any(n["id"] == target_model for n in diagnosis["dag_graph"]["nodes"]):
            raise ValueError(f"Unknown dbt target model: {target_model}")
        if build.returncode and diagnosis["recommended_action"] == "no_change":
            raise RuntimeError(f"dbt build failed outside the localized DAG: {build.stdout or build.stderr}")
        return {**diagnosis, "anomaly_scan": scan, "base_commit": repo.head}


def diagnose_repo(repo_path, *, dbt_subdir=".", target_model="mart_daily_revenue",
                  target_column="booked_cents", anomaly_config=None):
    """Run RCA on a disposable snapshot of HEAD without invoking a repair agent."""
    return _diagnose(GitWorktreeSandbox(repo_path), _relative_path(dbt_subdir),
                     target_model, target_column, anomaly_config)


def _agent(engine):
    if engine == "fixed":
        from faultline.agents.tools import run_rca_agent

        return run_rca_agent
    if engine == "react":
        try:
            from faultline.agents.react import run_react_agent
        except ModuleNotFoundError as exc:
            if exc.name != "react_agent":
                raise
            raise RuntimeError("The ReAct engine requires the react_agent module") from exc
        return run_react_agent
    raise ValueError("engine must be 'fixed' or 'react'")


def _local_proposer(stack, engine):
    from faultline.models import load_local_model

    generate, meta, cleanup = load_local_model()
    stack.callback(cleanup)

    def propose(context):
        messages = [
            {"role": "system", "content": "Repair the localized dbt model. Return only a single SQL SELECT."},
            {"role": "user", "content": json.dumps(context, default=str)},
        ]
        return generate(messages, max_new_tokens=768)

    return (generate if engine == "react" else propose), meta["label"]


def _checks(dag):
    return {"tests": {name: test["failures"] for name, test in dag["tests"].items()}}


def _holdout(result):
    if isinstance(result, bool):
        return {"passed": result, "summary": "Holdout passed." if result else "Holdout failed."}
    if not isinstance(result, dict):
        raise ValueError("holdout_fn must return a boolean or a report with passed or tests")
    tests = result.get("tests") or {}
    passed = result.get("passed", bool(tests)) is True and all(v == 0 for v in tests.values())
    return {**result, "passed": passed}


def run_repo_repair(repo_path, *, dbt_subdir=".", target_model="mart_daily_revenue",
                    target_column="booked_cents", engine="fixed", propose_fn=None,
                    holdout_fn=None, anomaly_config=None, dry_run=True, keep_branch=False,
                    open_pr=False, repo_slug=None, base_branch="main"):
    """Run on a trusted dbt project at HEAD. Dry runs discard the branch by default.

    Supply a proposal callback for offline testing. With no callback a repair
    uses the cached local model. A live PR publishes the new branch to GitHub.
    """
    from faultline.agents import pr_bot
    from faultline.analysis import rca

    repo = GitWorktreeSandbox(repo_path)
    subdir = _relative_path(dbt_subdir)
    diagnosis = _diagnose(repo, subdir, target_model, target_column, anomaly_config)
    report = {
        **diagnosis, "engine": engine, "llm_calls": 0, "patch": None, "git_diff": "",
        "branch": None, "commit": None, "dry_run": dry_run, "pr_body": None,
        "telemetry": {"model_label": "None"},
    }
    action = diagnosis["recommended_action"]
    if action in ("no_change", "block_upstream"):
        report["status"] = "blocked" if action == "block_upstream" else "no_change"
        report["pr_body"] = pr_bot.format_pr_body(report)
        return report
    if action != "repair":
        raise ValueError(f"Unknown RCA action: {action}")
    if open_pr and not dry_run:
        if not repo_slug or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo_slug, re.ASCII):
            raise ValueError("A live pull request requires repo_slug='owner/repo'")
        if not os.environ.get("GITHUB_TOKEN", "").strip():
            raise RuntimeError("A live pull request requires GITHUB_TOKEN")

    run_agent = _agent(engine)
    with repo, ExitStack() as stack:
        project = repo.path / subdir
        rca.run_dbt_build(project)
        report["before"] = _checks(rca.parse_dbt_dag(project))
        label = "Provided callback"
        if propose_fn is None:
            propose_fn, label = _local_proposer(stack, engine)
        result = run_agent(project, propose_fn, target_model=target_model, target_column=target_column)
        report.update(result)
        # A ReAct run can verify SQL without requesting the DAG tool. Preserve
        # the full, annotated graph from RCA for the PR in either case.
        report["dag_graph"] = diagnosis["dag_graph"]
        if report["status"] != "review":
            return report
        culprit = diagnosis["culprit_node"]
        if report["culprit_node"] != culprit or result.get("model_name", culprit) != culprit:
            raise RuntimeError("Repair agent disagreed with the initial diagnosis")
        report["telemetry"] = {
            "model_label": label, "prompt_tokens": result.get("prompt_tokens", 0),
            "completion_tokens": result.get("completion_tokens", 0), "duration_ms": result.get("total_ms", 0),
            **(result.get("telemetry") or {}),
        }
        node = next(n for n in diagnosis["dag_graph"]["nodes"] if n["id"] == culprit)
        sql = result["validated_sql"]
        model = repo.apply_sql_edit(subdir / _relative_path(node["path"]), sql)
        diff = repo.git_diff()
        build = rca.run_dbt_build(project)
        dag = rca.parse_dbt_dag(project)
        report["after"] = _checks(dag)
        if build.returncode or not dag["tests"] or any(
            t["status"] != "pass" or t["failures"] for t in dag["tests"].values()
        ):
            return {**report, "status": "failed", "patch": None, "error": "dbt verification failed"}
        report["holdout"] = {"summary": "No separate holdout was supplied."}
        if holdout_fn is not None:
            report["holdout"] = _holdout(holdout_fn(project))
            if not report["holdout"]["passed"]:
                return {**report, "status": "failed", "patch": None, "error": "Holdout failed"}
        if not diff or diff != repo.git_diff() or model.read_bytes() != sql.encode("utf-8"):
            raise RuntimeError("Expected an unchanged, nonempty verified SQL edit")
        report.update(patch=diff, git_diff=diff)
        report["pr_body"] = pr_bot.format_pr_body(report)
        if not dry_run or keep_branch:
            report["commit"] = repo.commit_repair(pr_bot.format_pr_title(report))
            report["branch"] = repo.branch
        if open_pr:
            if not dry_run:
                _git(repo.path, "push", f"https://github.com/{repo_slug}.git",
                     f"HEAD:refs/heads/{repo.branch}")
            report["pr"] = pr_bot.create_github_pr(
                report, repo=repo_slug or "", head=repo.branch, base=base_branch, dry_run=dry_run,
            )
        repo.keep_branch = not dry_run or keep_branch
        return report
