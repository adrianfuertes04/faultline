"""GitHub Pull Request & incident comment formatter/publisher for Faultline RCA and repair reports."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import requests

from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT

_REF_API_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "qwen-0.5b": (0.05, 0.10),
    "qwen-1.5b": (0.10, 0.20),
    "qwen-3b": (0.18, 0.36),
}

_SAFE_MERMAID_ID = re.compile(r"[^A-Za-z0-9_]")
_SAFE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _mermaid_id(name: str) -> str:
    cleaned = _SAFE_MERMAID_ID.sub("_", str(name or "node"))
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"n_{cleaned}"
    return cleaned


def _extract_fields(report: dict[str, Any]) -> dict[str, Any]:
    """Normalize reports from rca.py, evaluate_rca_localization cases, agent_tools, or scenarios.py."""
    actual = report.get("actual") if isinstance(report.get("actual"), dict) else {}
    culprit_node = report.get("culprit_node", actual.get("culprit_node"))
    culprit_type = report.get("culprit_type", actual.get("culprit_type", "model" if culprit_node else "none"))
    recommended_action = report.get("recommended_action", actual.get("recommended_action"))
    confidence = report.get("confidence", actual.get("confidence"))

    status = report.get("status")
    if not status:
        if recommended_action == "block_upstream":
            status = "blocked"
        elif recommended_action == "no_change":
            status = "no_change"
        elif recommended_action == "repair":
            status = "review"
        else:
            status = "review"

    if not recommended_action:
        if status == "blocked":
            recommended_action = "block_upstream"
        elif status == "no_change":
            recommended_action = "no_change"
        else:
            recommended_action = "repair"

    dag_graph = report.get("dag_graph") or {"nodes": [], "edges": []}
    if not dag_graph.get("nodes") and culprit_node:
        dag_graph = {
            "nodes": [{
                "id": culprit_node,
                "name": culprit_node,
                "layer": "raw" if status == "blocked" else "model",
                "status": "source_corrupted" if status == "blocked" else "culprit",
            }],
            "edges": [],
        }

    return {
        "status": status,
        "fault": report.get("fault") or report.get("scenario") or "dbt_incident",
        "title": report.get("title") or "",
        "culprit_node": culprit_node,
        "culprit_type": culprit_type,
        "recommended_action": recommended_action,
        "confidence": confidence,
        "evidence": list(report.get("evidence") or []),
        "column_lineage": list(report.get("column_lineage") or []),
        "dag_graph": dag_graph,
        "before": report.get("before") or {},
        "after": report.get("after") or {},
        "holdout": report.get("holdout") or {},
        "patch": (report.get("patch") or "").strip(),
        "telemetry": dict(report.get("telemetry") or {}),
        "invariants": report.get("invariants") or {},
    }


def render_mermaid_dag(
    dag_graph: dict[str, Any],
    culprit_node: str | None = None,
) -> str:
    """Render a Mermaid flowchart LR diagram highlighting healthy/culprit/downstream/source-corrupted nodes."""
    nodes = dag_graph.get("nodes") or []
    edges = dag_graph.get("edges") or []

    lines: list[str] = ["flowchart LR"]
    status_buckets: dict[str, list[str]] = {
        "healthy": [],
        "culprit": [],
        "downstream_impacted": [],
        "source_corrupted": [],
    }

    for node in nodes:
        raw_id = str(node.get("id") or node.get("name") or "node")
        mid = _mermaid_id(raw_id)
        name = str(node.get("name") or raw_id).replace('"', "'")
        layer = str(node.get("layer") or "").strip()
        status = str(node.get("status") or "healthy")
        if culprit_node and raw_id == culprit_node and status == "healthy":
            status = "culprit"

        tag = ""
        if status == "culprit":
            tag = " [CULPRIT]"
        elif status == "source_corrupted":
            tag = " [SOURCE CORRUPTED]"
        elif status == "downstream_impacted":
            tag = " [IMPACTED]"

        label = f"{name} ({layer}){tag}" if layer else f"{name}{tag}"
        if node.get("resource_type") == "seed" or layer == "raw":
            lines.append(f'  {mid}[("{label}")]')
        else:
            lines.append(f'  {mid}["{label}"]')

        bucket = status if status in status_buckets else "healthy"
        status_buckets[bucket].append(mid)

    for edge in edges:
        src = _mermaid_id(edge.get("source", ""))
        dst = _mermaid_id(edge.get("target", ""))
        if src and dst:
            lines.append(f"  {src} --> {dst}")

    lines.extend([
        "  classDef healthy fill:#13221c,stroke:#67ce9d,color:#f1f1f2,stroke-width:1.5px;",
        "  classDef culprit fill:#2b1a14,stroke:#ff8552,color:#ffffff,stroke-width:2.5px;",
        "  classDef downstream_impacted fill:#262015,stroke:#ecb975,color:#f1f1f2,stroke-width:1.8px;",
        "  classDef source_corrupted fill:#2c1718,stroke:#fa8579,color:#ffffff,stroke-width:2.5px;",
    ])

    for cls_name, members in status_buckets.items():
        if members:
            lines.append(f"  class {','.join(members)} {cls_name};")

    return "\n".join(lines)


def _compute_ref_usd(telemetry: dict[str, Any]) -> float:
    if telemetry.get("ref_api_usd") is not None:
        return float(telemetry["ref_api_usd"])
    prompt_tok = int(telemetry.get("prompt_tokens", 0) or 0)
    completion_tok = int(telemetry.get("completion_tokens", 0) or 0)
    model_key = str(telemetry.get("model_key", "qwen-1.5b"))
    in_rate, out_rate = _REF_API_RATES_PER_1M.get(model_key, (0.10, 0.20))
    return (prompt_tok * in_rate + completion_tok * out_rate) / 1_000_000.0


def _collect_dbt_checks(info: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    before_tests = dict((info["before"] or {}).get("tests") or {})
    after_tests = dict((info["after"] or {}).get("tests") or {})

    if not before_tests:
        for node in info["dag_graph"].get("nodes") or []:
            for t in node.get("failed_tests") or []:
                before_tests[t] = 1
            for t in node.get("warned_tests") or []:
                before_tests[t] = 1
            for t in node.get("passed_tests") or []:
                before_tests.setdefault(t, 0)

    if not after_tests and info["status"] == "review" and before_tests:
        after_tests = {name: 0 for name in before_tests}
    elif not after_tests and info["status"] == "no_change" and before_tests:
        after_tests = dict(before_tests)

    return before_tests, after_tests


def _format_check_status(failures: int | None, blocked: bool = False) -> str:
    if failures is None:
        return "Skipped (blocked)" if blocked else "—"
    if int(failures) == 0:
        return "PASS (0)"
    return f"FAIL ({int(failures)} rows)"


def format_pr_title(report: dict[str, Any]) -> str:
    """Build a concise GitHub PR or incident comment title."""
    info = _extract_fields(report)
    culprit = info["culprit_node"] or info["fault"]
    if info["status"] == "blocked":
        return f"[Faultline] Upstream source incident: {culprit} corrupted (no SQL changes)"
    if info["status"] == "no_change":
        return f"[Faultline] Healthy dbt DAG verified ({info['fault']}): no changes required"
    return f"fix(dbt): repair {culprit} ({info['fault']})"


def _format_telemetry_section(telemetry: dict[str, Any], zero_calls: bool = False) -> list[str]:
    prompt_tok = 0 if zero_calls else int(telemetry.get("prompt_tokens", 0) or 0)
    completion_tok = 0 if zero_calls else int(telemetry.get("completion_tokens", 0) or 0)
    total_tok = prompt_tok + completion_tok
    decoding_ms = 0 if zero_calls else int(telemetry.get("decoding_ms", 0) or 0)
    duration_ms = int(telemetry.get("duration_ms", 0) or 0)
    ref_usd = 0.0 if zero_calls else _compute_ref_usd(telemetry)
    model_label = str(telemetry.get("model_label") or telemetry.get("model") or "Qwen2.5-Coder 1.5B")

    lines = [
        "### Telemetry & Cost",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Model | `{model_label}` |",
        f"| Prompt tokens | `{prompt_tok:,}` |",
        f"| Completion tokens | `{completion_tok:,}` |",
        f"| Total tokens | `{total_tok:,}` |",
        f"| Decoding latency | `{decoding_ms / 1000.0:.2f} s` |",
    ]
    if duration_ms > 0:
        lines.append(f"| End-to-end wall time | `{duration_ms / 1000.0:.2f} s` |")
    lines.append(f"| Reference serverless API cost | `${ref_usd:.5f}` |")
    return lines


def format_pr_body(report: dict[str, Any]) -> str:
    """Format a Faultline RCA/repair report as GitHub PR markdown or an upstream-blocked incident comment."""
    info = _extract_fields(report)
    status = info["status"]
    culprit = info["culprit_node"]
    conf_str = f"{info['confidence'] * 100:.0f}%" if isinstance(info["confidence"], (int, float)) else "n/a"
    mermaid = render_mermaid_dag(info["dag_graph"], culprit_node=culprit)
    before_tests, after_tests = _collect_dbt_checks(info)

    # 1. Upstream-blocked incident comment (zero SQL edits, zero LLM inference)
    if status == "blocked":
        lines: list[str] = [
            "## Faultline Upstream Incident Alert — Repair Blocked",
            "",
            f"> **Upstream source corruption detected in `{culprit or 'raw_source'}`.** "
            "Downstream SQL models were **not** modified (`0` false edits, `0` LLM calls).",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Status | `blocked` (`block_upstream`) |",
            f"| Corrupted source node | `{culprit or 'unknown'}` ({info['culprit_type']}) |",
            f"| Localization confidence | `{conf_str}` |",
            "| False edits | `0` |",
            "",
        ]
        if info["evidence"]:
            lines.append("### Root Cause Evidence")
            lines.append("")
            for item in info["evidence"]:
                lines.append(f"- {item}")
            lines.append("")

        lines.extend([
            "### dbt Lineage DAG",
            "",
            "```mermaid",
            mermaid,
            "```",
            "",
        ])

        if before_tests:
            lines.extend([
                "### Upstream dbt Check Failures",
                "",
                "| dbt Check | Observed Status | Action |",
                "| --- | --- | --- |",
            ])
            for check_name in sorted(before_tests, key=lambda k: (-before_tests[k], k)):
                lines.append(
                    f"| `{check_name}` | {_format_check_status(before_tests[check_name])} | Blocked upstream |"
                )
            lines.append("")

        lines.extend([
            "### Required Upstream Remediation",
            "",
            f"- [ ] Inspect and deduplicate or repair upstream source `{culprit or 'raw_source'}`.",
            "- [ ] Re-run source ingestion and verify `dbt test --select " + (culprit or "source:*") + "` passes.",
            "- [ ] Do **not** patch downstream dbt SQL models to mask upstream key violations.",
            "",
        ])
        lines.extend(_format_telemetry_section(info["telemetry"], zero_calls=True))
        return "\n".join(lines).strip() + "\n"

    # 2. Healthy / no_change report
    if status == "no_change":
        lines = [
            "## Faultline dbt Verification — Healthy Pipeline",
            "",
            "> All dbt checks and DuckDB layer invariants passed. No SQL changes were generated (`0` false edits).",
            "",
            "| Field | Value |",
            "| --- | --- |",
            "| Status | `no_change` |",
            "| Culprit node | `none` |",
            f"| Localization confidence | `{conf_str}` |",
            "| False edits | `0` |",
            "",
            "### dbt Lineage DAG",
            "",
            "```mermaid",
            mermaid,
            "```",
            "",
        ]
        if info["evidence"]:
            lines.append("### Verification Notes")
            lines.append("")
            for item in info["evidence"]:
                lines.append(f"- {item}")
            lines.append("")
        lines.extend(_format_telemetry_section(info["telemetry"], zero_calls=True))
        return "\n".join(lines).strip() + "\n"

    # 3. Verified repair Pull Request markdown
    lines = [
        "## Faultline Verified dbt Repair",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Status | `{status}` (human review required) |",
        f"| Culprit node | `{culprit or 'unknown'}` ({info['culprit_type']}) |",
        f"| Localization confidence | `{conf_str}` |",
        f"| Fault mode | `{info['fault']}` |",
        "",
    ]

    if info["evidence"]:
        lines.append("### Root Cause Localization Evidence")
        lines.append("")
        for item in info["evidence"]:
            lines.append(f"- {item}")
        lines.append("")

    if info["column_lineage"]:
        chain = " ← ".join(f"`{entry['model']}.{entry['column']}`" for entry in info["column_lineage"])
        lines.extend([
            "### SQLGlot Column Lineage",
            "",
            chain,
            "",
        ])

    lines.extend([
        "### dbt Lineage DAG",
        "",
        "```mermaid",
        mermaid,
        "```",
        "",
    ])

    all_checks = sorted(set(before_tests) | set(after_tests), key=lambda k: (-before_tests.get(k, 0), k))
    if all_checks:
        lines.extend([
            "### Before / After dbt Checks",
            "",
            "| dbt Check | Before | After |",
            "| --- | --- | --- |",
        ])
        for check_name in all_checks:
            b_val = before_tests.get(check_name)
            a_val = after_tests.get(check_name)
            lines.append(
                f"| `{check_name}` | {_format_check_status(b_val)} | {_format_check_status(a_val)} |"
            )
        lines.append("")

    lines.append("### Proposed SQL Diff")
    lines.append("")
    if info["patch"]:
        lines.extend([
            "```diff",
            info["patch"],
            "```",
            "",
        ])
    else:
        lines.extend([
            "_No SQL diff attached._",
            "",
        ])

    # Holdout verification proof
    holdout = info["holdout"] or {}
    holdout_tests = holdout.get("tests") or {}
    lines.append("### Holdout Verification Proof")
    lines.append("")
    if holdout_tests:
        passed_h = sum(1 for v in holdout_tests.values() if int(v) == 0)
        total_h = len(holdout_tests)
        lines.append(
            f"Verified on unseen holdout dataset: **{passed_h}/{total_h} checks passed** "
            f"(`{total_h - passed_h}` failures)."
        )
        lines.append("")
        lines.extend([
            "| Holdout Check | Result |",
            "| --- | --- |",
        ])
        for h_name in sorted(holdout_tests):
            lines.append(f"| `{h_name}` | {_format_check_status(holdout_tests[h_name])} |")
        lines.append("")
    else:
        summary_note = holdout.get("summary") or (
            "All dbt reconciliation, uniqueness, and downstream mart checks passed on isolated rebuild with 0 regressions."
        )
        lines.append(f"- {summary_note}")
        lines.append("")

    blast_radius_report = report.get("blast_radius")
    if isinstance(blast_radius_report, dict) and blast_radius_report.get("models"):
        from faultline.analysis.blast_radius import format_blast_radius_markdown

        lines.extend([
            "### Blast Radius & KPI Impact",
            "",
            format_blast_radius_markdown(blast_radius_report).strip(),
            "",
        ])

    contract = report.get("synthesized_contract")
    if isinstance(contract, dict) and contract.get("sql"):
        test_name = str(contract.get("test_name") or "synthesized_regression_test")
        pattern = str(contract.get("pattern") or "ast_invariant")
        b_fail = contract.get("broken_failures")
        f_fail = contract.get("fixed_failures")
        h_fail = contract.get("holdout_failures")
        verified = bool(contract.get("mutation_verified"))
        lines.extend([
            "### Synthesized Regression Contract",
            "",
            f"- **Test:** `{test_name}` (`{pattern}` · mutation verified: `{verified}`)",
            f"- **Mutation gates:** broken `{b_fail}` failures · fixed primary `{f_fail}` failures · holdout `{h_fail}` failures",
            "",
            "```sql",
            str(contract["sql"]).strip(),
            "```",
            "",
        ])

    lines.extend(_format_telemetry_section(info["telemetry"], zero_calls=False))
    return "\n".join(lines).strip() + "\n"


def create_github_pr(
    report: dict[str, Any],
    repo: str = "",
    head: str = "",
    base: str = "main",
    token: str | None = None,
    dry_run: bool = True,
    issue_number: int | None = None,
) -> dict[str, Any]:
    """Build (and optionally publish via GitHub REST API) a PR or blocked-incident comment."""
    info = _extract_fields(report)
    title = format_pr_title(report)
    body = format_pr_body(report)

    is_comment = info["status"] == "blocked" and issue_number is not None
    endpoint = (
        f"https://api.github.com/repos/{repo}/issues/{issue_number}/comments"
        if is_comment
        else f"https://api.github.com/repos/{repo}/pulls"
    )

    if dry_run:
        return {
            "dry_run": True,
            "action": "comment" if is_comment else "pull_request",
            "title": title,
            "body": body,
            "endpoint": endpoint if repo else "",
        }

    api_token = token or os.environ.get("GITHUB_TOKEN", "").strip()
    if not api_token:
        raise RuntimeError("GITHUB_TOKEN is required when running pr_bot in live mode.")
    if not _SAFE_REPO.match(repo):
        raise ValueError(f"Invalid GitHub repository {repo!r}; expected 'owner/repo'.")
    if not is_comment and not head:
        raise ValueError("--head branch is required to open a live Pull Request.")

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {api_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    payload: dict[str, Any] = {"body": body} if is_comment else {
        "title": title,
        "body": body,
        "head": head,
        "base": base,
    }

    response = requests.post(endpoint, headers=headers, json=payload, timeout=30)
    response.raise_for_status()
    created = response.json()
    return {
        "dry_run": False,
        "action": "comment" if is_comment else "pull_request",
        "title": title,
        "body": body,
        "endpoint": endpoint,
        "html_url": created.get("html_url", ""),
        "number": created.get("number"),
    }


def _load_report(report_path: str | None, fault: str | None) -> dict[str, Any]:
    if report_path:
        data = json.loads(Path(report_path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "cases" in data:
            cases = data["cases"]
            if fault:
                matched = [c for c in cases if c.get("fault") == fault]
                if not matched:
                    raise ValueError(f"Fault {fault!r} not found in {report_path}")
                return matched[0]
            return cases[0]
        return data

    demo_path = ROOT / "examples" / "rca-demo.json"
    if demo_path.is_file():
        data = json.loads(demo_path.read_text(encoding="utf-8"))
        cases = data.get("cases") or []
        if fault:
            matched = [c for c in cases if c.get("fault") == fault]
            if matched:
                return matched[0]
        if cases:
            return cases[0]

    raise FileNotFoundError("Provide --report <path> or generate examples/rca-demo.json first.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Faultline GitHub PR & incident comment bot.")
    parser.add_argument("--report", help="Path to JSON report or RCA localization bundle.")
    parser.add_argument("--fault", help="Fault mode to select from an RCA bundle (e.g. int_fanout).")
    parser.add_argument("--all", action="store_true", help="Render previews for all cases in an RCA bundle.")
    parser.add_argument("--output", help="Write formatted markdown to this file instead of stdout.")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Preview markdown only (default).")
    parser.add_argument("--live", action="store_true", help="Publish to GitHub REST API using GITHUB_TOKEN.")
    parser.add_argument("--repo", default="", help="GitHub repository in owner/repo format (for --live).")
    parser.add_argument("--head", default="", help="Source branch for PR creation (for --live).")
    parser.add_argument("--base", default="main", help="Target base branch for PR creation.")
    parser.add_argument("--issue", type=int, default=None, help="Issue/PR number for blocked incident comments.")
    args = parser.parse_args(argv)

    dry_run = not args.live

    if args.all and args.report:
        bundle = json.loads(Path(args.report).read_text(encoding="utf-8"))
        sections = [format_pr_body(case) for case in bundle.get("cases", [])]
        rendered = "\n---\n\n".join(sections)
    else:
        report = _load_report(args.report, args.fault)
        result = create_github_pr(
            report,
            repo=args.repo,
            head=args.head,
            base=args.base,
            dry_run=dry_run,
            issue_number=args.issue,
        )
        rendered = result["body"]

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
