"""Faultline command line. Optional integrations load only on dispatch."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def build_parser():
    parser = argparse.ArgumentParser(prog="faultline", description="Diagnose and verify dbt SQL repairs.")
    commands = parser.add_subparsers(dest="command", required=True)
    diagnose = commands.add_parser("diagnose", help="Build committed HEAD and localize the root cause")
    repair = commands.add_parser("repair", help="Verify a repair in a disposable Git worktree")
    for command in (diagnose, repair):
        command.add_argument("repo", nargs="?", default=argparse.SUPPRESS, help="Trusted Git checkout")
        command.add_argument("--repo", "--repo-path", default=".", help="Git root (default: current directory)")
        command.add_argument("--dbt-subdir", default=".", help="Project directory relative to the Git root")
        command.add_argument("--target-model", default="mart_daily_revenue")
        command.add_argument("--target-column", default="booked_cents")
        command.add_argument("--anomaly-config", type=Path, help="JSON file of scan_duckdb_metrics arguments")
    repair.add_argument("--engine", choices=("fixed", "react"), default="fixed")
    repair.add_argument("--sql-file", type=Path, help="Provide SQL for the fixed agent instead of local inference")
    mode = repair.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Discard the checkout and branch (default)")
    mode.add_argument("--commit", dest="dry_run", action="store_false", help="Commit and retain the repair branch")
    repair.add_argument("--keep-branch", action="store_true", help="Retain a local commit even in dry-run mode")
    repair.add_argument("--open-pr", action="store_true", help="Preview a PR, or push and open it with --commit")
    repair.add_argument("--repo-slug", help="GitHub owner/repository for --open-pr")
    repair.add_argument("--base-branch", default="main")
    evaluate = commands.add_parser("eval", help="Summarize or verify the benchmark, or evaluate a local model")
    evaluate.add_argument("--summary", action="store_true")
    evaluate.add_argument("--verify-oracles", action="store_true")
    evaluate.add_argument("--model", help="Run model evaluation, e.g. qwen-1.5b (default: no inference)")
    evaluate.add_argument("--split", choices=("train", "test"), default="test")
    evaluate.add_argument("--strategy", choices=("baseline", "diagnosed"), default="diagnosed")
    evaluate.add_argument("--max-attempts", type=int, default=2)
    evaluate.add_argument("--adapter", type=Path)
    evaluate.add_argument("--out", type=Path)
    security = commands.add_parser("security", help="Run the offline security checks")
    drift = commands.add_parser("drift", help="Benchmark drift detectors on NYC taxi data")
    drift.add_argument("--from-parquet", action="store_true", help="Read cached TLC Parquet files instead of the replay")
    for command in (security, drift):
        command.add_argument("--out", type=Path, help="Write the full JSON report instead of printing a summary")
    figures = commands.add_parser("figures", help="Generate the six paper figures as SVGs")
    figures.add_argument("--out-dir", type=Path, default=Path("docs/figures"), help="Output directory (default: %(default)s)")
    serve = commands.add_parser("serve", help="Start the FastAPI runner")
    serve.add_argument("--host", default=os.environ.get("FAULTLINE_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=os.environ.get("FAULTLINE_PORT", "8731"))
    mcp = commands.add_parser("mcp", help="Start an MCP server over stdio")
    mcp.add_argument("--server", choices=("review", "active"), default="review")
    return parser


def _evaluate(args, parser):
    if args.model:
        if args.summary or args.verify_oracles:
            parser.error("--model cannot be combined with --summary or --verify-oracles")
        command = ["eval_benchmark", "--model", args.model, "--split", args.split,
                   "--strategy", args.strategy, "--max-attempts", str(args.max_attempts)]
        if args.adapter:
            command.extend(["--adapter", str(args.adapter)])
        if args.out:
            command.extend(["--out", str(args.out)])
    else:
        if args.adapter or args.out:
            parser.error("--adapter and --out require --model")
        command = ["benchmark_suite"]
        if args.summary:
            command.append("--summary")
        if args.verify_oracles:
            command.append("--verify-oracles")
    return subprocess.call([sys.executable, "-m", *command])


def _benchmark(args):
    if args.command == "security":
        from adversarial_eval import evaluate

        report = evaluate()
    else:
        from nyc_drift_benchmark import run_benchmark

        report = run_benchmark(from_parquet=args.from_parquet)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8", newline="\n")
        return

    if args.command == "security":
        summary = {k: v for k, v in report.items() if k not in ("classes", "vectors")}
    else:
        summary = {
            "isolation_forest_backend": report["isolation_forest_backend"],
            "incident_days": {
                name: {key: scores[key] for key in ("precision", "recall", "f1")}
                for name, scores in report["incident_days"].items()
            },
        }
    print(json.dumps(summary, indent=2, allow_nan=False))


def _figures(out_dir):
    from tempfile import TemporaryDirectory

    from paper_figures import generate

    # generate() returns no paths. Stage the batch so unrelated SVGs are never listed.
    out_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out_dir) as tmp:
        generate(Path(tmp))
        for svg in sorted(Path(tmp).glob("*.svg")):
            path = svg.replace(out_dir / svg.name)
            print(f"{path} ({path.stat().st_size} bytes)")


def _repository(args, parser):
    from .pipeline import diagnose_repo, run_repo_repair

    options = dict(dbt_subdir=args.dbt_subdir, target_model=args.target_model, target_column=args.target_column)
    if args.anomaly_config:
        options["anomaly_config"] = json.loads(args.anomaly_config.read_text(encoding="utf-8"))
    if args.command == "diagnose":
        return diagnose_repo(args.repo, **options)
    if args.sql_file:
        if args.engine != "fixed":
            parser.error("--sql-file requires --engine fixed")
        sql = args.sql_file.read_text(encoding="utf-8")
        options["propose_fn"] = lambda context: sql
    return run_repo_repair(
        args.repo, **options, engine=args.engine, dry_run=args.dry_run, keep_branch=args.keep_branch,
        open_pr=args.open_pr, repo_slug=args.repo_slug, base_branch=args.base_branch,
    )


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "eval":
            return _evaluate(args, parser)
        if args.command in ("security", "drift"):
            _benchmark(args)
        elif args.command == "figures":
            _figures(args.out_dir)
        elif args.command == "serve":
            import uvicorn
            from server import make_app

            uvicorn.run(make_app(), host=args.host, port=args.port, proxy_headers=False)
        elif args.command == "mcp":
            if args.server == "active":
                from agent_tools import SERVER
            else:
                from review_server import SERVER
            SERVER.run(transport="stdio")
        else:
            report = _repository(args, parser)
            print(json.dumps(report, indent=2, default=str))
            return int(report.get("status") == "failed")
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"faultline: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
