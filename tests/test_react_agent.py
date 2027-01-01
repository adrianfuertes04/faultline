"""CPU-only ReAct protocol tests and optional real dbt/LangGraph runs."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from faultline.agents import react as agent


HAS_INTEGRATION = shutil.which("dbt") and all(
    importlib.util.find_spec(name) for name in ("langgraph", "mcp", "dbt")
)
MODEL = "int_order_payments"
FIX = """WITH by_order AS (
    SELECT order_id, SUM(amount_cents) AS paid_cents, COUNT(*) AS payment_events
    FROM stg_payments GROUP BY order_id
)
SELECT o.order_id, o.order_date, o.channel, o.order_cents AS booked_cents,
       COALESCE(p.paid_cents, 0) AS paid_cents, COALESCE(p.payment_events, 0) AS payment_events
FROM stg_orders o LEFT JOIN by_order p ON o.order_id = p.order_id
"""


def action(tool, **args):
    return json.dumps({"thought": "Check evidence", "tool": tool, "args": args})


def sandbox(sql=FIX):
    return action("run_dbt_sandbox", model_name=MODEL, candidate_sql=sql)


def review(sql=FIX, model=MODEL):
    return action("submit_decision", status="review", culprit_node=model, model_name=model,
                  sql=sql, rationale="Pre-aggregate payments to preserve the order grain.")


def scripted(*actions):
    return Mock(side_effect=list(actions))


def observation(messages):
    text = messages[-1]["content"].removeprefix("Observation: ")
    return json.loads(text.rsplit("\nTurns left:", 1)[0])


class ProtocolTests(unittest.TestCase):
    def test_plain_and_fenced_json(self):
        raw = action("read_model_sql", model_name=MODEL)
        for content in (raw, f" \n```json\n{raw}\n```\n"):
            self.assertEqual(agent.parse_action(content), json.loads(raw))

    def test_reject_malformed_or_ambiguous_json(self):
        valid = action("get_dag_lineage")
        for raw in ("{", "[]", "{}", "prefix " + valid, valid + valid, valid + " trailing",
                    valid.replace("{}", "[]"), valid.replace("{}", '{"limit":NaN}'),
                    valid.replace("{}", '{"limit":1,"limit":2}'),
                    valid.replace("{}", '{},"extra":false')):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                agent.parse_action(raw)

    def test_reject_unknown_tool_and_project_override(self):
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            agent.parse_action(action("execute_shell"))
        with self.assertRaisesRegex(ValueError, "project_dir"):
            agent.parse_action(action("read_model_sql", project_dir="..", model_name="other"))

    def test_duplicate_normalizes_order_and_sql_line_endings(self):
        first = action("query_duckdb_sample", sql="SELECT 1\r\nFROM x", limit=3)
        second = action("query_duckdb_sample", limit=3, sql="  SELECT 1\nFROM x\n")
        propose = scripted(first, second, action("submit_decision", status="no_change", rationale="OK"))
        with patch.object(agent, "_call_mcp", return_value={"rows": []}) as call:
            report = agent.run_react_agent(".", propose)
        call.assert_called_once()
        self.assertIn("Duplicate", observation(propose.call_args.args[0])["error"])
        self.assertEqual(report["status"], "no_change")
        self.assertEqual(report["llm_calls"], 3)

    def test_budget_counts_invalid_actions_and_duplicates(self):
        for raw, count in (("bad JSON", 0), (action("read_model_sql", model_name="nonexistent"), 8)):
            with self.subTest(raw=raw):
                generate = Mock(return_value={"raw": raw, "prompt_tokens": 4, "tokens": 2})
                report = agent.run_react_agent(".", generate)
                self.assertEqual(report["status"], "failed")
                self.assertIn("budget", report["rationale"])
                self.assertEqual(generate.call_count, 8)
                self.assertEqual(len(report["steps"]), 8)
                self.assertEqual(report["tool_calls"], count)
                self.assertEqual((report["prompt_tokens"], report["completion_tokens"]), (32, 16))
                self.assertIsNone(report["patch"])

    def test_zero_budget_never_calls_model(self):
        generate = Mock(side_effect=AssertionError("unexpected generation"))
        report = agent.run_react_agent(".", generate, max_steps=0)
        self.assertEqual(report["status"], "failed")
        generate.assert_not_called()

    def test_unverified_review_is_an_observation_and_not_terminal(self):
        propose = scripted(review(), action("submit_decision", status="blocked", culprit_node="raw_orders",
                                            rationale="Source issue"))
        report = agent.run_react_agent(".", propose)
        self.assertIn("run_dbt_sandbox", observation(propose.call_args.args[0])["error"])
        self.assertEqual(report["status"], "blocked")
        self.assertIsNone(report["patch"])


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "models").mkdir()
        (self.root / "models" / f"{MODEL}.sql").write_text("select 1\n", encoding="utf-8")

    def test_read_model_sql_restricts_paths(self):
        self.assertEqual(agent.read_model_sql(self.root, MODEL)["sql"], "select 1\n")
        for name in ("../secret", r"..\secret", str(self.root / "secret"), "/etc/passwd",
                     "foo.sql", "bad-name", "foo\n", "a:b", "1foo", "", None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                agent.read_model_sql(self.root, name)
        with self.assertRaises(FileNotFoundError):
            agent.read_model_sql(self.root, "missing")

    def test_reject_resolved_path_outside_models(self):
        # Simulate the resolved target even on Windows hosts without symlink privileges.
        original = Path.resolve
        def resolve(path):
            if path.name == f"{MODEL}.sql":
                return self.root / "outside.sql"
            return original(path)

        with patch.object(Path, "resolve", resolve), self.assertRaises(ValueError):
            agent.read_model_sql(self.root, MODEL)

    def test_failed_sandbox_cannot_authorize_review(self):
        with patch.object(agent, "_call_mcp", return_value={"passed": False, "validated_sql": FIX}):
            report = agent.run_react_agent(self.root, scripted(sandbox(), review()), max_steps=2)
        self.assertEqual(report["status"], "failed")
        self.assertIn("Unverified", report["steps"][-1]["observation"]["error"])
        self.assertIsNone(report["patch"])

    def test_review_bound_to_proposal_and_session(self):
        sql = "select 'a  b'\nfrom stg_orders"
        verified = {"passed": True, "validated_sql": "SELECT 'a  b' FROM {{ ref('stg_orders') }}\n"}
        propose = scripted(review(sql), sandbox(sql), review(sql, "stg_orders"),
                           review(sql.replace("a  b", "a b")), review(" \t" + sql.replace("\n", "\r\n")))
        with patch.object(agent, "_call_mcp", return_value=verified):
            report = agent.run_react_agent(self.root, propose, max_steps=5)
        for index in (0, 2, 3):
            self.assertIn("Unverified", report["steps"][index]["observation"]["error"])
        self.assertEqual(report["status"], "review")
        self.assertIn("+" + verified["validated_sql"], report["patch"])
        other = agent.run_react_agent(self.root, scripted(review(sql)), max_steps=1)
        self.assertEqual(other["status"], "failed")
        self.assertIsNone(other["patch"])

    def test_review_uses_matching_earlier_pass(self):
        verified = {"passed": True, "validated_sql": FIX}
        with patch.object(agent, "_call_mcp", side_effect=[verified, {"passed": False}]):
            report = agent.run_react_agent(self.root, scripted(sandbox(), sandbox("select 0"), review()))
        self.assertEqual(report["sandbox_result"], verified)
        self.assertEqual(report["status"], "review")


def snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@unittest.skipUnless(HAS_INTEGRATION, "requires dbt CLI, LangGraph and MCP")
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from faultline.analysis import rca

        tmp = tempfile.TemporaryDirectory(prefix="faultline_react_")
        cls.addClassCleanup(tmp.cleanup)
        cls.fanout = rca.build_multilayer_dag_project(Path(tmp.name) / "fanout", fault="int_fanout")
        cls.source = rca.build_multilayer_dag_project(Path(tmp.name) / "source", fault="raw_source_duplicate")
        for project in (cls.fanout, cls.source):
            rca.run_dbt_build(project)

    def test_fanout_repair_with_real_observations(self):
        before = snapshot(self.fanout)

        def generate(messages, max_new_tokens=220):
            self.assertGreater(max_new_tokens, 220)
            if len(messages) == 2:
                raw = action("get_dag_lineage")
            else:
                obs = observation(messages)
                if "nodes" in obs:
                    self.assertIn(MODEL, obs["upstream_models"])
                    raw = action("profile_join_cardinality", left_table="stg_orders",
                                 right_table="stg_payments", join_key="order_id")
                elif "fanout_multiplier" in obs:
                    self.assertGreater(obs["fanout_multiplier"], 1)
                    raw = action("read_model_sql", model_name=MODEL)
                elif "sql" in obs:
                    self.assertIn("ref('stg_payments')", obs["sql"])
                    raw = sandbox()
                else:
                    self.assertTrue(obs.get("passed"), obs)
                    raw = review()
            return {"raw": raw, "sql": "ignored", "prompt_tokens": 10, "tokens": 6}

        report = agent.run_react_agent(self.fanout, generate)
        self.assertEqual(report["status"], "review")
        self.assertEqual(report["culprit_node"], MODEL)
        self.assertEqual(report["model_name"], MODEL)
        self.assertTrue(report["sandbox_result"]["passed"])
        self.assertTrue(report["dag_graph"]["edges"])
        tools = ["get_dag_lineage", "profile_join_cardinality", "read_model_sql",
                 "run_dbt_sandbox", "submit_decision"]
        self.assertEqual([step["tool"] for step in report["steps"]], tools)
        self.assertEqual((report["tool_calls"], report["llm_calls"]), (5, 5))
        spans = report["otel_trace"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual([s["name"] for s in spans[2::2]], ["faultline." + tool for tool in tools])
        self.assertTrue(all(s["parentSpanId"] == spans[0]["spanId"] for s in spans[1:]))
        self.assertTrue(report["patch"].startswith(f"--- a/models/{MODEL}.sql\n+++ b/models/{MODEL}.sql\n@@"))
        if shutil.which("git"):
            subprocess.run(["git", "apply", "--check", "--no-index", "-"], cwd=self.fanout,
                           input=report["patch"].encode(), check=True)
        self.assertEqual(before, snapshot(self.fanout))

    def test_source_blocked_without_patch(self):
        before = snapshot(self.source)

        def generate(messages):
            if len(messages) == 2:
                return action("get_dag_lineage")
            nodes = observation(messages)["nodes"]
            corrupted = [n["id"] for n in nodes if n["status"] == "source_corrupted"]
            self.assertEqual(corrupted, ["raw_orders"])
            return action("submit_decision", status="blocked", culprit_node=corrupted[0],
                          model_name=None, sql=None, rationale="Duplicate order keys in source")

        report = agent.run_react_agent(self.source, generate)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["recommended_action"], "block_upstream")
        self.assertEqual(report["culprit_node"], "raw_orders")
        self.assertIsNone(report["patch"])
        self.assertIsNone(report["sandbox_result"])
        self.assertEqual(report["llm_calls"], 2)
        self.assertEqual(before, snapshot(self.source))

    def test_fixed_vs_react_ablation(self):
        fixed = Mock(return_value={"sql": FIX, "prompt_tokens": 30, "tokens": 10})
        react = scripted(*[{"raw": raw, "prompt_tokens": 20, "tokens": 5}
                           for raw in (action("get_dag_lineage"), sandbox(), review())])
        result = agent.compare_fixed_vs_react(self.fanout, fixed, react, expected_culprit=MODEL)
        self.assertEqual(set(result), {"fixed", "react"})
        for name, calls, tools, tokens in (("fixed", 1, 4, 40), ("react", 3, 3, 75)):
            row = result[name]
            self.assertEqual(row["status"], "review")
            self.assertTrue(row["verified"])
            self.assertTrue(row["culprit_correct"])
            self.assertEqual(row["tool_calls"], tools)
            self.assertEqual(row["llm_calls"], calls)
            self.assertEqual(row["total_tokens"], tokens)
            self.assertGreater(row["elapsed_ms"], 0)


if __name__ == "__main__":
    unittest.main()
