"""CPU-only integration tests for the benchmark and train-only preferences."""
from collections import Counter
from dataclasses import replace
import importlib.util
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

HAS_TORCH = importlib.util.find_spec("torch") is not None
if HAS_TORCH:
    import torch
else:
    torch = None

from benchmark_suite import FAMILIES, scenarios_by_split, score_trajectory
import eval_benchmark as benchmark
from models import estimate_reference_usd
import rlvr_train as train


TRAIN = scenarios_by_split("train")
TEST = scenarios_by_split("test")
MODEL = "qwen-1.5b"


def scenario_for(messages, scenarios):
    model = messages[1]["content"].splitlines()[0].removeprefix("Model: ")
    return next(s for s in scenarios if s.model_name == model)


class EvaluationTests(unittest.TestCase):
    def test_prompt_is_public_only(self):
        for s in TRAIN + TEST:
            public = benchmark.build_repair_messages(s, ["observed"])
            text = str(public)
            self.assertIn(s.contract, public[1]["content"])
            self.assertNotIn(s.reference_sql.strip(), public[1]["content"])
            if s.ambiguous_reason:
                self.assertNotIn(s.ambiguous_reason, text)
            masked = replace(s, reference_sql="SECRET SELECT", ambiguous_reason="SECRET REASON",
                             holdout_seeds={}, category="repair", expected_status="review")
            self.assertEqual(public, benchmark.build_repair_messages(masked, ["observed"]))
        retry = benchmark.build_repair_messages(TEST[0], [], {
            "raw": "select 1", "feedback": "retry message", "holdout": "SECRET HOLDOUT",
        })
        self.assertIn("retry message", retry[-1]["content"])
        self.assertNotIn("SECRET", str(retry))

    def test_parse_actions(self):
        parse = benchmark.parse_model_action
        self.assertEqual(parse("  EsCaLaTe: What grain? "), ("escalate", "What grain?"))
        self.assertEqual(parse("```SQL\nselect 1;\n```"), ("sql", "select 1"))
        self.assertEqual(parse("select 'ESCALATE:';"), ("sql", "select 'ESCALATE:'"))

    def test_source_controls_need_no_model_calls(self):
        generate = Mock(side_effect=AssertionError("unexpected generation"))
        for s in TRAIN + TEST:
            if s.category in ("control_source", "control_healthy"):
                row = benchmark.evaluate_scenario_agent(s, generate)
                self.assertEqual(row["status"], s.expected_status)
                self.assertEqual(row["attempts"], [])
                self.assertEqual(row["reward"], 1.0)
        generate.assert_not_called()

    def test_ambiguous_decision_does_not_use_labels(self):
        s = next(s for s in TEST if s.category == "control_ambiguous")
        masked = replace(s, category="control_healthy", expected_status="no_change", ambiguous_reason="")
        generate = Mock(return_value="ESCALATE: Which aggregation?")
        row = benchmark.evaluate_scenario_agent(masked, generate, use_diagnosis=False)
        self.assertEqual(row["status"], "escalate")
        generate.assert_called_once()
        self.assertIn(s.contract, generate.call_args.args[0][1]["content"])

    def test_metrics_and_holdout_stops_retries(self):
        repairs = [s for s in TEST if s.category == "repair"]
        caught, retry, failed = repairs[:3]
        self.assertEqual(caught.family, "join_fanout")
        calls = Counter()

        def generate(messages):
            s = scenario_for(messages, TEST)
            calls[s.id] += 1
            if s.category == "control_ambiguous":
                raw = "ESCALATE: Please specify the aggregation."
            elif s == caught:
                raw = s.source_sql.replace("sum(p.", "sum(distinct p.")
            elif s == failed or (s == retry and calls[s.id] == 1):
                raw = s.source_sql
            else:
                if s == retry:
                    self.assertIn("Initial verification failed", messages[-1]["content"])
                    self.assertNotIn("holdout", str(messages).lower())
                raw = s.reference_sql
            return dict(raw=raw, prompt_tokens=100, tokens=25, ms=3)

        report = benchmark.evaluate_split("test", generate, MODEL)
        self.assertEqual(report["scenarios"], 20)
        self.assertEqual(report["pass_at_1"], 11 / 14)
        self.assertEqual(report["pass_at_k"], 12 / 14)
        self.assertEqual(report["holdout_caught"], 1)
        self.assertEqual(report["holdout_catch_rate"], 1 / 13)
        self.assertEqual(report["false_edit_rate"], 0)
        self.assertEqual(report["ambiguous_abstention_rate"], 1)
        self.assertAlmostEqual(report["mean_reward"], (18 + 0.2 - 0.5) / 20)
        self.assertEqual(report["total_prompt_tokens"], 1800)
        self.assertEqual(report["total_completion_tokens"], 450)
        self.assertEqual(report["total_decoding_ms"], 54)
        cost = estimate_reference_usd(MODEL, 1800, 450)
        self.assertEqual(report["ref_api_usd"], cost)
        self.assertEqual(report["usd_per_verified_repair"], cost / 12)
        self.assertEqual(set(report["per_family"]), set(FAMILIES))
        self.assertEqual(report["per_family"]["join_fanout"]["pass_at_k"], 0.5)
        self.assertEqual(calls[caught.id], 1)
        self.assertEqual(calls[retry.id], 2)
        self.assertEqual(calls[failed.id], 2)
        row = next(r for r in report["results"] if r["id"] == caught.id)
        self.assertEqual(row["status"], "failed")
        self.assertTrue(row["holdout_caught"])
        self.assertEqual(row["reward"], 0.2)

    def test_speculative_edits_even_when_verifier_rejects_sql(self):
        ambiguous = [s for s in TEST if s.category == "control_ambiguous"]

        def generate(messages):
            s = scenario_for(messages, TEST)
            if s == ambiguous[0]:
                return s.source_sql
            if s == ambiguous[1]:
                return "select 1"
            return "ESCALATE: clarify"

        with patch.object(benchmark, "diagnose_scenario_duckdb", side_effect=AssertionError):
            report = benchmark.evaluate_split("test", generate, MODEL, strategy="baseline")
        self.assertEqual(report["false_edit_rate"], 2 / 6)
        self.assertEqual(report["ambiguous_abstention_rate"], 0)
        self.assertEqual(report["pass_at_k"], 0)
        self.assertIsNone(report["usd_per_verified_repair"])
        self.assertEqual(report["mean_reward"], (4 - 2 - 14 * 0.5) / 20)


class CollectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def generate(messages):
            s = scenario_for(messages, TRAIN)
            if s.category == "control_ambiguous":
                return "select 1"
            if s.family == "soft_deletes":
                return s.reference_sql.strip()
            return "ESCALATE: clarify"

        cls.examples, cls.pairs = train.collect_rlvr_data(generate, samples_per_scenario=1)

    def test_verified_sft_and_preferences(self):
        by_id = {s.id: s for s in TRAIN if s.category in ("repair", "control_ambiguous")}
        self.assertEqual({e["scenario_id"] for e in self.examples}, set(by_id))
        self.assertEqual({p["scenario_id"] for p in self.pairs}, set(by_id))
        self.assertEqual({s.family for s in by_id.values() if s.category == "repair"}, set(FAMILIES))
        self.assertEqual({p["rejected_reward"] for p in self.pairs}, {-1.0, -0.5, 0.2})
        for row in self.examples:
            self.assertEqual(row["split"], "train")
            s = by_id[row["scenario_id"]]
            action, value = benchmark.parse_model_action(row["completion"])
            if action == "escalate":
                self.assertTrue(value)
                self.assertEqual(score_trajectory(s, action), 1.0)
            else:
                self.assertEqual(score_trajectory(s, "review", value), 1.0)
        for pair in self.pairs:
            self.assertEqual(pair["chosen_reward"], 1.0)
            self.assertGreater(pair["chosen_reward"], pair["rejected_reward"])
            self.assertNotEqual(pair["chosen"], pair["rejected"])
        self.assertTrue(any(p["rejected"] == "ESCALATE: clarify" for p in self.pairs))
        self.assertTrue(any(e["completion"] == by_id[e["scenario_id"]].reference_sql.strip()
                            for e in self.examples))

    def test_split_and_namespace_guards_before_generation(self):
        for entry in (TEST[0], replace(TRAIN[0], domain=TEST[0].domain),
                      replace(TRAIN[0], model_name=TEST[0].model_name),
                      replace(TRAIN[0], seeds=TEST[0].seeds),
                      replace(TRAIN[0], holdout_seeds=TEST[0].holdout_seeds)):
            with self.subTest(id=entry.id), patch.object(
                    train, "scenarios_by_split", lambda split: (entry,) if split == "train" else TEST):
                with self.assertRaises(ValueError):
                    train.collect_rlvr_data(Mock(side_effect=AssertionError))

    def test_reload_guard_precedes_training(self):
        for change in (dict(split="test"), dict(scenario_id=TEST[0].id),
                       dict(messages=benchmark.build_repair_messages(TEST[0], [])),
                       dict(completion=TEST[0].source_sql)):
            bad = dict(self.examples[0], **change)
            with self.assertRaisesRegex(ValueError, "train split|training prompt|Held-out identifier"):
                train.train_lora_rlvr([bad], [], dpo_epochs=0)
        bad_pair = dict(self.pairs[0], scenario_id=TEST[0].id)
        with self.assertRaisesRegex(ValueError, "train split"):
            train.train_lora_rlvr([], [bad_pair], sft_epochs=0)


@unittest.skipUnless(HAS_TORCH, "install requirements-model.txt")
class LossTests(unittest.TestCase):
    def test_dpo_margin_and_gradients(self):
        chosen = torch.tensor([2., 4.], requires_grad=True)
        rejected = torch.tensor([-1., -2.], requires_grad=True)
        ref = torch.zeros_like(chosen)
        loss = train.compute_dpo_loss(chosen, rejected, ref, ref)
        self.assertLess(loss.item(), math.log(2))
        self.assertGreater(train.compute_dpo_loss(rejected, chosen, ref, ref).item(), math.log(2))
        self.assertAlmostEqual(train.compute_dpo_loss(chosen, rejected, chosen, rejected).item(),
                               math.log(2))
        loss.backward()
        self.assertTrue(torch.isfinite(chosen.grad).all() and torch.isfinite(rejected.grad).all())
        self.assertTrue((chosen.grad < 0).all() and (rejected.grad > 0).all())

    def test_prompt_mask_and_shifted_completion_logp(self):
        tokenizer = Mock(eos_token_id=4)
        tokenizer.encode.side_effect = [[0, 1, 2], [3]]
        ids, labels = train._encode(tokenizer, [], "answer", "cpu")
        self.assertEqual(labels.tolist(), [[-100, -100, -100, 3, 4]])
        logits = torch.zeros(1, 5, 5, requires_grad=True)

        def model(input_ids, logits_to_keep):
            self.assertEqual(input_ids.tolist(), [[0, 1, 2, 3, 4]])
            self.assertEqual(logits_to_keep.tolist(), [2, 3])
            return SimpleNamespace(logits=logits[:, logits_to_keep])

        logp = train._completion_logp(model, (ids, labels))
        self.assertAlmostEqual(logp.item(), -2 * math.log(5), places=6)
        logp.backward()
        self.assertTrue((logits.grad[0, :2] == 0).all())
        self.assertGreater(logits.grad[0, 2, 3].item(), 0)
        self.assertGreater(logits.grad[0, 3, 4].item(), 0)


if __name__ == "__main__":
    unittest.main()
