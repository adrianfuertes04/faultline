"""CLI and Git tests, plus optional end-to-end dbt verification."""

import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
from faultline.cli import build_parser, main
from faultline.pipeline import run_repo_repair
from faultline.worktree import GitWorktreeSandbox

HAS_AGENT_TOOLS = all(importlib.util.find_spec(m) for m in ("faultline.agents.tools", "mcp", "langgraph"))


class CliTests(unittest.TestCase):
    def test_help_without_site_packages(self):
        for command in ([], ["diagnose"], ["repair"], ["eval"], ["security"], ["drift"], ["figures"],
                        ["enterprise-repair"], ["monitor"], ["fuzz"], ["blast-radius"],
                        ["synthesize-tests"], ["compound-repair"], ["serve"], ["mcp"]):
            with self.subTest(command=command):
                proc = subprocess.run(
                    [sys.executable, "-S", "-m", "faultline.cli", *command, "--help"],
                    cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(SRC)), text=True, capture_output=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage: faultline", proc.stdout)
                self.assertEqual(proc.stderr, "")

    def test_extension_offline_commands(self):
        for cmd in ("enterprise-repair", "monitor", "fuzz", "blast-radius", "synthesize-tests", "compound-repair"):
            with self.subTest(command=cmd):
                out = json.loads(self.run_cli(cmd, "--offline"))
                self.assertIsInstance(out, dict)
                self.assertTrue(out)

    def test_extension_mock_dispatch(self):
        fuzz_report = {
            "reference_evaluation": {"total_references": 1, "passed": 1, "false_rejections": 0},
            "mutant_evaluation": {"total_mutants": 1, "caught": 1, "missed": 0, "catch_rate": 1.0,
                                  "reward_dates_caught": True},
        }
        fuzz_mod = Mock()
        fuzz_mod.evaluate_fuzzer_suite.return_value = fuzz_report
        with patch.dict(sys.modules, {"faultline.evaluation.fuzzer": fuzz_mod}):
            summary = json.loads(self.run_cli("fuzz"))
            fuzz_mod.evaluate_fuzzer_suite.assert_called_once_with()
            self.assertEqual(summary["mutant_evaluation"]["caught"], 1)

        mon_report = {"summary": {"days_monitored": 21, "false_alert_days": 0}}
        mon_mod = Mock()
        mon_mod.run_drift_monitor_demo.return_value = mon_report
        with patch.dict(sys.modules, {"faultline.analysis.drift_monitor": mon_mod}):
            summary = json.loads(self.run_cli("monitor", "--orders", "100", "--days", "7"))
            mon_mod.run_drift_monitor_demo.assert_called_once()
            self.assertEqual(summary["days_monitored"], 21)

    def test_parser(self):
        parse = build_parser().parse_args
        self.assertEqual(parse(["diagnose", "repo"]).repo, "repo")
        self.assertEqual(parse(["diagnose", "--repo", "repo"]).repo, "repo")
        self.assertTrue(parse(["repair"]).dry_run)
        repair = parse(["repair", "--engine", "react", "--dbt-subdir", "project", "--commit"])
        self.assertEqual((repair.engine, repair.dbt_subdir, repair.dry_run), ("react", "project", False))
        self.assertTrue(parse(["eval", "--verify-oracles"]).verify_oracles)
        self.assertEqual(parse(["serve", "--port", "8000"]).port, 8000)
        self.assertEqual(parse(["mcp", "--server", "active"]).server, "active")

    def test_benchmark_and_figure_args(self):
        parse = build_parser().parse_args
        for command in ("security", "drift"):
            self.assertIsNone(parse([command]).out)
            self.assertEqual(parse([command, "--out", "report.json"]).out, Path("report.json"))
        self.assertFalse(parse(["drift"]).from_parquet)
        self.assertTrue(parse(["drift", "--from-parquet"]).from_parquet)
        self.assertEqual(parse(["figures"]).out_dir, Path("docs/figures"))
        self.assertEqual(parse(["figures", "--out-dir", "plots"]).out_dir, Path("plots"))

    def run_cli(self, *args):
        with patch("sys.stdout", new_callable=StringIO) as stdout:
            self.assertEqual(main(list(args)), 0)
        return stdout.getvalue()

    def test_security_summary_and_report(self):
        totals = {"blocked_vectors": 1, "bypassed_vectors": 0, "skipped_vectors": 0, "block_rate": 1.0}
        report = dict(totals, classes={"sql": {"blocked": 1}}, vectors=[{"status": "blocked"}])
        security = Mock()
        security.evaluate.return_value = report
        with patch.dict(sys.modules, {"faultline.evaluation.adversarial": security}), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(json.loads(self.run_cli("security")), totals)
            security.evaluate.assert_called_once_with()
            out = Path(tmp) / "reports" / "security.json"
            self.assertEqual(self.run_cli("security", "--out", str(out)), "")
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), report)

    def test_drift_summary_and_parquet_report(self):
        metrics = {"precision": 0.5, "recall": 1.0, "f1": 2 / 3}
        report = {
            "isolation_forest_backend": "pure_python_fallback",
            "incident_days": {name: dict(metrics, tp=1) for name in ("ensemble", "new_detector")},
            "series": [{"trips": 123}],
        }
        drift = Mock()
        drift.run_benchmark.return_value = report
        with patch.dict(sys.modules, {"faultline.evaluation.nyc_drift": drift}), tempfile.TemporaryDirectory() as tmp:
            summary = json.loads(self.run_cli("drift"))
            drift.run_benchmark.assert_called_once_with(from_parquet=False)
            self.assertEqual(summary["incident_days"], {"ensemble": metrics, "new_detector": metrics})
            self.assertNotIn("series", summary)
            out = Path(tmp) / "drift.json"
            self.assertEqual(self.run_cli("drift", "--from-parquet", "--out", str(out)), "")
            drift.run_benchmark.assert_called_with(from_parquet=True)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8")), report)

    def test_figures_lists_generated_paths_and_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plots"
            out.mkdir()
            unrelated = out / "other.svg"
            unrelated.write_bytes(b"existing")
            lines = self.run_cli("figures", "--out-dir", str(out)).splitlines()
            figures = sorted(out.glob("fig*.svg"))
            self.assertEqual(len(figures), 6)
            self.assertEqual(lines, [f"{path} ({path.stat().st_size} bytes)" for path in figures])
            self.assertEqual(unrelated.read_bytes(), b"existing")


class GitFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="faultline_test_")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def baseline(self):
        self.git("add", ".")
        self.git("commit", "-m", "fixture")
        self.head = self.git("rev-parse", "HEAD")
        self.trees = self.git("worktree", "list", "--porcelain")

    def assert_clean(self, *branches):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual(self.git("worktree", "list", "--porcelain"), self.trees)
        self.assertEqual(set(self.git("branch", "--format=%(refname:short)").splitlines()), {"main", *branches})


class GitWorktreeTests(GitFixture):
    def setUp(self):
        super().setUp()
        (self.repo / "model.sql").write_text("select 1\n", encoding="utf-8")
        self.baseline()

    def test_requires_git_root(self):
        with self.assertRaises(ValueError):
            GitWorktreeSandbox(self.repo.parent)

    def test_commit_isolated_sql_only(self):
        with GitWorktreeSandbox(self.repo, keep_branch=True) as box:
            checkout = box.path
            self.assertNotEqual(checkout, self.repo)
            self.assertIn(box.branch, self.git("worktree", "list", "--porcelain"))
            box.apply_sql_edit("model.sql", "select 2\n")
            (checkout / "lab.duckdb").write_bytes(b"generated")
            self.assertIn("+select 2", box.git_diff())
            self.assertEqual(self.git("status", "--porcelain"), "")
            commit = box.commit_repair("repair")
            self.assertEqual(self.git("rev-parse", box.branch), commit)
            self.assertEqual(self.git("log", "-1", "--format=%an", commit), "Faultline Bot")
            self.assertEqual(self.git("show", f"{commit}:model.sql"), "select 2")
            self.assertEqual(self.git("ls-tree", "--name-only", commit), "model.sql")
        self.assertFalse(checkout.exists())
        self.assertEqual((self.repo / "model.sql").read_text(), "select 1\n")
        self.assert_clean(box.branch)

    def test_reject_unsafe_edits_and_discard_dry_run(self):
        with GitWorktreeSandbox(self.repo) as box:
            for path in ("../escape.sql", r"..\escape.sql", "models/../../escape.sql",
                         self.repo / "model.sql", ".git/config.sql", "seeds.csv", "C:/escape.sql"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    box.apply_sql_edit(path, "select 2")
            self.assertFalse((box.path.parent / "escape.sql").exists())
            box.apply_sql_edit("model.sql", "select 3\n")
        self.assert_clean()

    def test_symlink_to_caller_is_rejected(self):
        with GitWorktreeSandbox(self.repo) as box:
            if os.name == "nt":
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "New-Item -ItemType Junction -Path link -Target $env:FIXTURE_TARGET -ErrorAction Stop"],
                    cwd=box.path, env=dict(os.environ, FIXTURE_TARGET=str(self.repo)),
                    capture_output=True, check=True,
                )
            else:
                (box.path / "link").symlink_to(self.repo, target_is_directory=True)
            try:
                with self.assertRaises(ValueError):
                    box.apply_sql_edit("link/model.sql", "select 2")
            finally:
                link = box.path / "link"
                if link.is_junction():
                    link.rmdir()
                else:
                    link.unlink()
        self.assert_clean()

    def test_abort_discards_branch_and_preserves_dirty_checkout(self):
        (self.repo / "model.sql").write_text("caller edit\n", encoding="utf-8")
        self.git("add", "model.sql")
        before = self.git("diff", "--cached")
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with GitWorktreeSandbox(self.repo) as box:
                checkout = box.path
                self.assertEqual((checkout / "model.sql").read_text(), "select 1\n")
                box.apply_sql_edit("model.sql", "select 2\n")
                box.commit_repair("temporary")
                raise RuntimeError("abort")
        self.assertFalse(checkout.exists())
        self.assertEqual(self.git("diff", "--cached"), before)
        self.assertEqual(self.git("diff"), "")
        self.assertEqual(self.git("branch", "--list").strip(), "* main")
        self.assertEqual(self.git("worktree", "list", "--porcelain"), self.trees)


@unittest.skipUnless(shutil.which("dbt") and HAS_AGENT_TOOLS, "dbt + mcp + langgraph required")
class RepoRepairTests(GitFixture):
    def project(self, fault, subdir="."):
        from faultline.analysis import rca

        rca.build_multilayer_dag_project(self.repo / subdir, fault=fault)
        self.baseline()

    def test_fixed_repair_dry_run(self):
        from faultline.analysis import rca

        self.project("int_fanout")
        stub_fix = Mock(return_value={"sql": rca._INT_ORDER_PAYMENTS_HEALTHY})

        def holdout(project):
            self.assertNotEqual(project, self.repo)
            self.assertTrue((project / "lab.duckdb").is_file())
            self.assertIn("payments_by_order", (project / "models/int_order_payments.sql").read_text())
            return {"tests": {"isolated_project": 0}}

        result = run_repo_repair(self.repo, engine="fixed", propose_fn=stub_fix, dry_run=True,
                                 holdout_fn=holdout, open_pr=True)
        self.assertEqual(result["status"], "review", result.get("error"))
        self.assertEqual(result["culprit_node"], "int_order_payments")
        self.assertEqual(stub_fix.call_count, 1)
        self.assertTrue(result["dag_graph"]["nodes"])
        self.assertTrue(result["holdout"]["passed"])
        self.assertTrue(result["pr"]["dry_run"])
        self.assertIn("diff --git a/models/int_order_payments.sql", result["git_diff"])
        self.assertEqual(result["git_diff"], result["patch"])
        self.assertIn("```mermaid", result["pr_body"])
        self.assertIn("payments_by_order", result["pr_body"])
        self.assertFalse((self.repo / "target").exists())
        self.assert_clean()

    def test_react_keeps_only_verified_subproject_commit(self):
        from faultline.analysis import rca

        self.project("int_fanout", "analytics")
        model = "int_order_payments"
        sql = rca._INT_ORDER_PAYMENTS_HEALTHY
        actions = [
            ("run_dbt_sandbox", dict(model_name=model, candidate_sql=sql)),
            ("submit_decision", dict(status="review", culprit_node=model, model_name=model,
                                     sql=sql, rationale="Tests pass with one row per order.")),
        ]
        propose = Mock(side_effect=[
            json.dumps({"thought": "Check fanout", "tool": tool, "args": args}) for tool, args in actions
        ])
        result = run_repo_repair(
            self.repo, dbt_subdir="analytics", engine="react", propose_fn=propose, keep_branch=True,
            anomaly_config=dict(table="mart_daily_revenue", date_col="order_date",
                                metric_sqls={"booked": "sum(booked_cents)"}),
        )
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["llm_calls"], 2)
        self.assertTrue(result["anomaly_scan"]["metrics"]["booked"]["points"])
        self.assertTrue(result["dag_graph"]["nodes"])
        self.assertEqual(self.git("rev-parse", result["branch"]), result["commit"])
        self.assertEqual(self.git("diff", "--name-only", "main", result["branch"]),
                         "analytics/models/int_order_payments.sql")
        self.assert_clean(result["branch"])

    def test_source_and_healthy_never_open_worktree(self):
        self.project("raw_source_duplicate", "project")
        with patch.object(GitWorktreeSandbox, "__enter__", side_effect=AssertionError("unexpected worktree")):
            for fault, status in (("raw_source_duplicate", "blocked"), ("healthy", "no_change")):
                with self.subTest(fault=fault):
                    if fault == "healthy":
                        self.project(fault, "project")
                    propose = Mock(side_effect=AssertionError("unexpected LLM call"))
                    result = run_repo_repair(self.repo, dbt_subdir="project", propose_fn=propose)
                    self.assertEqual(result["status"], status)
                    self.assertEqual(result["llm_calls"], 0)
                    self.assertIsNone(result["patch"])
                    propose.assert_not_called()
                    self.assert_clean()


if __name__ == "__main__":
    unittest.main()
