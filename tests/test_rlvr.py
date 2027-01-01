"""CPU-only integration tests for the benchmark and train-only preferences."""
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
import importlib.util
import io
import json
import math
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

HAS_TORCH = importlib.util.find_spec("torch") is not None
if HAS_TORCH:
    import torch
else:
    torch = None

from faultline.evaluation.benchmark_suite import FAMILIES, scenarios_by_split, score_trajectory
from faultline.evaluation import runner as benchmark
from faultline import models
from faultline.models import estimate_reference_usd
from faultline.training import rlvr as train


TRAIN = scenarios_by_split("train")
TEST = scenarios_by_split("test")
MODEL = "qwen-1.5b"


def scenario_for(messages, scenarios):
    model = messages[1]["content"].splitlines()[0].removeprefix("Model: ")
    return next(s for s in scenarios if s.model_name == model)


class EvaluationTests(unittest.TestCase):
    def test_unknown_split(self):
        with self.assertRaisesRegex(ValueError, "Unknown split: unknown"):
            benchmark._scenarios_for_split("unknown")

    @unittest.skipUnless(importlib.util.find_spec("faultline.evaluation.eval_v2"), "optional eval_v2 suite")
    def test_eval_v2_is_available_and_forbidden_for_training(self):
        from faultline.evaluation.eval_v2 import get_eval_v2_scenarios

        scenarios = benchmark._scenarios_for_split("eval_v2")
        self.assertEqual(scenarios, get_eval_v2_scenarios())
        self.assertTrue(scenarios)
        inventory, forbidden = train._train_inventory()
        self.assertTrue(train._namespace(scenarios) <= forbidden)
        self.assertTrue(inventory.keys().isdisjoint(s.id for s in scenarios))
        bad = dict(scenario_id=TRAIN[0].id, split="train",
                   messages=benchmark.build_repair_messages(TRAIN[0], []),
                   completion=scenarios[0].model_name.upper())
        with self.assertRaisesRegex(ValueError, "Held-out identifier"):
            train._validate_data([bad], [])

    def test_openai_ceiling_uses_frozen_prompt_and_duckdb(self):
        scenario = next(s for s in TEST if s.category == "repair")
        generate = Mock(side_effect=[scenario.source_sql, scenario.reference_sql])
        cleanup = Mock()
        output = io.StringIO()
        argv = ["faultline.evaluation.runner", "--openai-model", "ceiling", "--base-url", "http://localhost/v1",
                "--split", "test", "--max-attempts", "2"]
        with (patch("sys.argv", argv), redirect_stdout(output),
              patch.object(benchmark, "scenarios_by_split", return_value=[scenario]),
              patch.object(models, "load_openai_compatible",
                           return_value=(generate, {"model": "ceiling"}, cleanup)) as loader):
            benchmark.main()
        loader.assert_called_once_with("ceiling", base_url="http://localhost/v1")
        cleanup.assert_called_once_with()
        report = json.loads(output.getvalue())
        self.assertEqual(report["model_key"], "ceiling")
        self.assertEqual((report["pass_at_1"], report["pass_at_k"]), (0, 1))
        self.assertEqual(generate.call_count, 2)
        for call in generate.call_args_list:
            self.assertEqual(call.args[0][0], {"role": "system", "content": benchmark.SYSTEM_PROMPT})

    def test_missing_bitsandbytes_fails_before_loading(self):
        with patch.object(importlib.util, "find_spec", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "bitsandbytes"):
                models.load_local_model(qlora=True)
            with self.assertRaisesRegex(RuntimeError, "bitsandbytes"):
                train.train_grpo_rlvr(qlora=True)

    def test_nf4_checkpoint_configuration(self):
        torch_stub = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False),
                                     float16="fp16", float32="fp32")
        transformers = SimpleNamespace(AutoModelForCausalLM=Mock(), AutoTokenizer=Mock(),
                                       BitsAndBytesConfig=Mock())
        with (patch.dict("sys.modules", torch=torch_stub, transformers=transformers),
              patch.object(importlib.util, "find_spec", return_value=object()),
              patch.object(models, "is_model_cached", return_value=True)):
            model, _, _ = models._load_checkpoint("qwen-7b", qlora=True)
        transformers.BitsAndBytesConfig.assert_called_once_with(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype="fp16",
            bnb_4bit_use_double_quant=True,
        )
        options = transformers.AutoModelForCausalLM.from_pretrained.call_args.kwargs
        self.assertEqual(options["device_map"], {"": "cpu"})
        self.assertIs(options["quantization_config"], transformers.BitsAndBytesConfig.return_value)
        model.to.assert_not_called()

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

    def test_temperature_cycle_and_diverse_cap(self):
        scenario = next(s for s in TRAIN if s.family == "join_fanout" and s.category == "repair")
        seen = []

        def generate(messages, *, temperature):
            seen.append(temperature)
            return f"ESCALATE: question {len(seen)}"

        with patch.object(train, "_train_inventory", return_value=({scenario.id: scenario}, set())):
            _, pairs = train.collect_rlvr_data(generate, temperatures=(0.2, 0.6, 0.9),
                                               samples_per_scenario=5, max_pairs_per_scenario=3)
            self.assertEqual(seen, [0.2, 0.6, 0.9, 0.2, 0.6])
            self.assertEqual(len(pairs), 3)
            self.assertEqual({p["rejected_reward"] for p in pairs[:2]}, {-0.5, 0.2})
            self.assertEqual(pairs[2]["rejected"], train.validate_candidate_sql(scenario, scenario.source_sql))
            _, legacy = train.collect_rlvr_data(lambda messages: scenario.reference_sql,
                                                temperatures=(0.4,), max_pairs_per_scenario=1)
            self.assertEqual(len(legacy), 1)

    def test_group_advantages(self):
        for rewards in ([], [1.0], [0.2] * 4, [0.0, 1e-8]):
            self.assertEqual(train.compute_group_advantages(rewards), [0.0] * len(rewards))
        values = train.compute_group_advantages([-1.0, 0.0, 1.0])
        self.assertAlmostEqual(sum(values), 0)
        self.assertAlmostEqual(values[2], 1 / (math.sqrt(2 / 3) + 1e-6))
        self.assertEqual(values[0], -values[2])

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


@unittest.skipUnless(HAS_TORCH, "install requirements/model.txt")
class LossTests(unittest.TestCase):
    def test_decoding_overrides_and_greedy_fallback(self):
        class Inputs(dict):
            input_ids = torch.tensor([[1, 2]])

            def to(self, device):
                return self

        model = Mock()
        model.generate.return_value = torch.tensor([[1, 2, 3]])
        tokenizer = Mock(return_value=Inputs(), eos_token_id=3)
        with patch.object(models, "_load_checkpoint", return_value=(model, tokenizer, "cpu")):
            generate, meta, cleanup = benchmark.load_model_with_adapter(
                MODEL, sample=True, qlora=True, temperature=0.6, top_p=0.8,
            )
        self.addCleanup(cleanup)
        self.assertTrue(meta["qlora"])
        for overrides, expected in (({}, (0.6, 0.8)), (dict(temperature=0.3, top_p=0.7), (0.3, 0.7))):
            generate([], **overrides)
            opts = model.generate.call_args.kwargs
            self.assertTrue(opts["do_sample"])
            self.assertEqual((opts["temperature"], opts["top_p"]), expected)
        generate([], temperature=0)
        opts = model.generate.call_args.kwargs
        self.assertFalse(opts["do_sample"])
        self.assertNotIn("temperature", opts)
        self.assertNotIn("top_p", opts)
        self.assertEqual(benchmark._decoding_options(False, 0.6, 0.9), {"do_sample": False})

    def test_online_grpo_guidance_skip_and_epoch_flush(self):
        scenario = next(s for s in TRAIN if s.category == "repair")

        class TinyPolicy(torch.nn.Module):
            device = "cpu"

            def __init__(self):
                super().__init__()
                self.config = SimpleNamespace(use_cache=False)
                self.weight = torch.nn.Parameter(torch.tensor(0.0))
                self.temps = []
                self.reference = False
                self.passes = []

            @contextmanager
            def disable_adapter(self):
                self.reference = True
                try:
                    yield
                finally:
                    self.reference = False

            def generate(self, input_ids, temperature, **kwargs):
                assert not self.training and self.config.use_cache and not torch.is_grad_enabled()
                self.temps.append(temperature)
                token = 1 if len(self.temps) <= 2 else 2
                return torch.tensor([[0, token, 3]])

            def forward(self, input_ids, logits_to_keep):
                assert not self.config.use_cache
                self.passes.append((self.reference, torch.is_grad_enabled(), input_ids.tolist()[0]))
                scale = 0 if self.reference else self.weight
                logits = torch.tensor([0., -1., 1., 0.]) * scale
                return SimpleNamespace(logits=logits.expand(1, len(logits_to_keep), 4))

        model = TinyPolicy()
        tokenizer = Mock(eos_token_id=3)
        tokenizer.apply_chat_template.return_value = "prompt"
        tokenizer.encode.side_effect = lambda text, **kw: [0] if text == "prompt" else [2]
        tokenizer.decode.side_effect = lambda ids, **kw: (scenario.reference_sql if ids[0] == 2
                                                           else "ESCALATE: uncertain")
        with (patch.object(train, "_train_inventory", return_value=({scenario.id: scenario}, set())),
              patch.object(train, "_load_policy", return_value=(model, tokenizer, [model.weight])),
              patch.object(train, "_save_training", side_effect=lambda *a, **kw: kw),
              patch.object(train, "_score_action", wraps=train._score_action) as score):
            report = train.train_grpo_rlvr(sft_epochs=0, grpo_epochs=2, group_size=2,
                                           grad_accum=4, temperatures=(0.2, 0.8))
        self.assertEqual(score.call_count, 5)  # verified target plus every rollout
        self.assertEqual(model.temps, [0.2, 0.8] * 2)
        self.assertEqual(model.passes, [(ref, grad, [0, tok, 3]) for ref, grad in
                                       [(False, False), (True, False), (False, True)] for tok in (1, 2)])
        self.assertEqual(report["grpo_mean_rewards"], [-0.5, 1.0])
        self.assertEqual(report["grpo_verified_rates"], [0., 1.])
        self.assertEqual(report["grpo_optimizer_steps"], 1)
        self.assertGreater(model.weight.item(), 0)
        self.assertTrue(model.training and not model.config.use_cache)

    def test_cosine_accumulation_with_partial_batch(self):
        import random

        weight = torch.nn.Parameter(torch.tensor(0.0))
        with patch.object(train, "_step", wraps=train._step) as step:
            losses = train._fit([1., 2., 3.], lambda y: (weight - y) ** 2, [weight],
                                random.Random(42), 2, 0.01, 2, True)
        self.assertEqual(len(losses), 6)
        self.assertEqual(step.call_count, 4)
        self.assertGreater(weight.item(), 0)

    def test_kl_k3_and_pull_towards_reference(self):
        policy = torch.tensor([-1., -3.], requires_grad=True)
        ref = torch.tensor([-2., -2.])
        self.assertTrue((train.compute_kl_k3(policy, policy) == 0).all())
        self.assertTrue((train.compute_kl_k3(policy, ref) > 0).all())
        loss = train.compute_grpo_loss(policy, policy.detach(), ref, 0.)
        loss.backward()
        self.assertTrue((policy.grad * (policy.detach() - ref) > 0).all())
        self.assertTrue(torch.isfinite(policy.grad).all())

    def test_grpo_clipping_and_gradient_direction(self):
        for advantage in (-1., 1.):
            policy = torch.tensor([-2., -2., -2.], requires_grad=True)
            old = policy.detach() - torch.tensor([0., advantage * 0.5, -advantage * 0.5])
            loss = train.compute_grpo_loss(policy, old, old, advantage, kl_beta=0)
            self.assertEqual(loss.ndim, 0)
            loss.backward()
            self.assertTrue(torch.isfinite(policy.grad).all())
            self.assertLess(policy.grad[0].item() * advantage, 0)
            self.assertEqual(policy.grad[1].item(), 0)
            self.assertLess(policy.grad[2].item() * advantage, 0)

    def test_dpo_chosen_nll_anchor(self):
        chosen = torch.tensor(-2., requires_grad=True)
        zero = torch.tensor(0.)
        original = train.compute_dpo_loss(chosen, zero, zero, zero)
        anchored = train.compute_dpo_loss(chosen, zero, zero, zero, sft_chosen_nll=-chosen, sft_weight=0.3)
        self.assertAlmostEqual((anchored - original).item(), 0.6, places=6)
        (anchored - original).backward()
        self.assertAlmostEqual(chosen.grad.item(), -0.3)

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
        token_logps = train._completion_token_logps(model, (ids, labels))
        self.assertEqual(token_logps.shape, (2,))
        normalized = train._completion_logp(model, (ids, labels), normalize=True)
        self.assertAlmostEqual(normalized.item(), -math.log(5), places=6)
        self.assertTrue(torch.equal(normalized, token_logps.mean()))
        self.assertTrue(torch.equal(logp, token_logps.sum()))
        self.assertAlmostEqual(logp.item(), -2 * math.log(5), places=6)
        logp.backward()
        self.assertTrue((logits.grad[0, :2] == 0).all())
        self.assertGreater(logits.grad[0, 2, 3].item(), 0)
        self.assertGreater(logits.grad[0, 3, 4].item(), 0)


if __name__ == "__main__":
    unittest.main()
