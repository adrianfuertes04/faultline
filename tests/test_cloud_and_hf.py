"""Offline regression tests for the Hub bundle and BigQuery adapter."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from faultline.backends import bigquery as bq
from faultline.training import publish_hf as hf


ROOT = Path(__file__).resolve().parents[1]
CARD = ROOT / "huggingface/README.md"
SUMMARY = ROOT / "examples/rlvr-v2-summary.json"


class ModelCardTests(unittest.TestCase):
    def test_metadata_and_training_run(self):
        card = CARD.read_text(encoding="utf-8")
        start, header, body = card.split("---\n", 2)
        self.assertEqual(start, "")
        metadata = dict(line.split(": ", 1) for line in header.splitlines())
        self.assertEqual(metadata["base_model"], hf.BASE_MODEL)
        self.assertEqual(metadata["library_name"], "peft")
        self.assertEqual(metadata["license"], "apache-2.0")
        data = json.loads(SUMMARY.read_text(encoding="utf-8"))
        run = next(r for r in data["training_runs"] if r["id"] == "v2-qlora-grpo-3b")
        self.assertIn(f"{run['vram_peak_mb']:,.0f} MB", body)
        self.assertIn(f"{run['elapsed_s']:,.0f} s", body)
        self.assertIn(f"{data['train_split_scenarios']}-scenario", body)
        compile(body.split("```python\n")[1].split("```")[0], str(CARD), "exec")

    def test_evaluation_tables_match_recorded_runs(self):
        card = CARD.read_text(encoding="utf-8")
        data = json.loads(SUMMARY.read_text(encoding="utf-8"))
        for split, results in data["splits"].items():
            section = card.split(f"### `{split}`")[1].split("###")[0]
            for run in results["runs"]:
                ci = run["pass_at_k_ci"]
                self.assertIn(
                    f"| {run['pass_at_1']:.1%} | {run['verified_repairs']} / {run['repairs']} "
                    f"({run['pass_at_k']:.1%}) | {ci['ci_low']:.1%}–{ci['ci_high']:.1%} | "
                    f"{run['false_edits']} / {run['controls']} | {run['mean_reward']:g} |", section,
                )
            pair = next(c for c in results["comparisons"] if c["b_id"] == "v2-qlora-grpo-3b")
            for metric in ("pass_at_k_mcnemar", "exact_mcnemar"):
                self.assertIn(f"p = {pair[metric]['p_value']:.5f}", card)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.adapter = root / "adapter"
        self.stage = root / "stage"
        self.adapter.mkdir()
        self.config = self.adapter / "adapter_config.json"
        self.config.write_text(json.dumps({
            "base_model_name_or_path": r"C:\Users\secret\.t3\repo\.cache\models\qwen-3b",
            "peft_type": "LORA",
        }), encoding="utf-8")
        (self.adapter / "adapter_model.safetensors").write_bytes(b"mock weights")
        (self.adapter / "training_report.json").write_text("{}", encoding="utf-8")

    def stage_bundle(self):
        return hf.stage_adapter_bundle(self.adapter, self.stage, model_card=CARD, summary_json=SUMMARY)

    def test_only_portable_files_are_staged(self):
        original = self.config.read_bytes()
        manifest = self.stage_bundle()
        expected = {"README.md", "adapter_config.json", "adapter_model.safetensors", SUMMARY.name}
        self.assertEqual(set(manifest["files"]), expected)
        self.assertEqual({p.name for p in self.stage.iterdir()}, expected)
        self.assertEqual((self.stage / "README.md").read_bytes(), CARD.read_bytes())
        self.assertEqual((self.stage / SUMMARY.name).read_bytes(), SUMMARY.read_bytes())
        config = json.loads((self.stage / self.config.name).read_text(encoding="utf-8"))
        self.assertEqual(config["base_model_name_or_path"], hf.BASE_MODEL)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(hf.scan_for_path_leaks(self.stage), [])

    def test_detects_local_paths_in_text_and_json(self):
        for leak in (r"C:\Users\secret", "C:/Users/secret", ".t3", "adria\\"):
            with self.subTest(leak=leak):
                (self.adapter / "notes.md").write_text(leak, encoding="utf-8")
                self.config.write_text(json.dumps({"extra": leak}), encoding="utf-8")
                files = {name for name, _ in hf.scan_for_path_leaks(self.adapter)}
                self.assertEqual(files, {"notes.md", self.config.name})

    def test_leaked_config_rejected(self):
        self.config.write_text(json.dumps({"extra": r"C:\Users\secret"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "path leak"):
            self.stage_bundle()

    def test_rejects_missing_weights_and_preexisting_files(self):
        self.stage.mkdir()
        (self.stage / "notes.md").write_text("private", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "empty staging"):
            self.stage_bundle()
        (self.adapter / "adapter_model.safetensors").unlink()
        with self.assertRaises(FileNotFoundError):
            self.stage_bundle()

    def test_missing_token_fails_before_import(self):
        with patch.dict("os.environ", {"HF_TOKEN": ""}), patch.dict(sys.modules, {"huggingface_hub": None}):
            with self.assertRaisesRegex(ValueError, "HF_TOKEN"):
                hf.publish_to_hub("test/model", self.stage)

    def test_missing_hub_dependency_has_actionable_error(self):
        self.stage_bundle()
        with patch.dict(sys.modules, {"huggingface_hub": None}):
            with self.assertRaisesRegex(RuntimeError, "Install huggingface_hub"):
                hf.publish_to_hub("test/model", self.stage, token="mock")

    def test_rechecks_files_before_upload(self):
        self.stage_bundle()
        (self.stage / "README.md").write_text(r"C:\Users\secret", encoding="utf-8")
        hub = Mock()
        with patch.dict(sys.modules, {"huggingface_hub": hub}):
            with self.assertRaisesRegex(ValueError, "path leak"):
                hf.publish_to_hub("test/model", self.stage, token="mock")
        hub.HfApi.assert_not_called()


class BigQueryTests(unittest.TestCase):
    def test_transpiles_both_queries_for_all_scenarios(self):
        self.assertEqual(bq.verify_bigquery_transpilation(include_eval_v2=True), {
            "total_queries": 168, "transpiled_ok": 168, "failures": [], "pass_rate": 1.0,
        })

    def test_qualifies_only_matching_physical_tables(self):
        sql = """WITH recent AS (SELECT * FROM orders)
                 SELECT * FROM recent JOIN users USING (id) JOIN other.orders USING (id)"""
        result = bq.transpile_duckdb_to_bigquery(sql, dataset="my-project.warehouse",
                                                table_names=["orders", "recent"])
        self.assertIn("`my-project.warehouse.orders`", result)
        self.assertIn("FROM recent JOIN users", result)
        self.assertIn("JOIN other.orders", result)
        self.assertEqual(result.count("warehouse"), 1)

    def test_interval_and_window_expressions(self):
        result = bq.transpile_duckdb_to_bigquery("""
            SELECT CAST(ts AS TIMESTAMP) + INTERVAL '1' DAY AS tomorrow,
                   COALESCE(NULLIF(amount, 0), 1) AS value
            FROM events QUALIFY ROW_NUMBER() OVER (ORDER BY ts) = 1
        """, dataset="demo")
        for fragment in ("`demo.events`", "INTERVAL 1 DAY", "QUALIFY", "COALESCE", "NULLIF"):
            self.assertIn(fragment, result)

    def test_never_silently_truncates_sql(self):
        with self.assertRaisesRegex(ValueError, "single query"):
            bq.transpile_duckdb_to_bigquery("SELECT 1; SELECT 2")
        self.assertEqual(bq.transpile_duckdb_to_bigquery("SELECT ';';"), "SELECT ';'")

    def test_cost_guard_and_job_settings(self):
        client = Mock()
        cap = 1024**3
        for size in (0, cap, 2 * cap):
            with self.subTest(size=size):
                client.query.return_value.total_bytes_processed = size
                report = bq.dry_run_cost_guard("SELECT 1", project_id="demo",
                                               max_bytes_billed=cap, client=client)
                self.assertEqual(report, {
                    "total_bytes_processed": size, "within_guard": size <= cap,
                    "max_bytes_billed": cap, "estimated_free_tier_pct": 100 * size / 2**40,
                })
                config = client.query.call_args.kwargs["job_config"]
                self.assertIs(config.dry_run, True)
                self.assertIs(config.use_query_cache, False)
                self.assertEqual(config.maximum_bytes_billed, cap)

    def test_rejects_invalid_caps_before_contacting_client(self):
        client = Mock()
        for cap in (0, -1):
            with self.assertRaisesRegex(ValueError, "positive"):
                bq.dry_run_cost_guard("SELECT 1", project_id="demo", max_bytes_billed=cap, client=client)
        client.query.assert_not_called()

    def test_missing_estimate_fails_closed(self):
        client = Mock()
        client.query.return_value.total_bytes_processed = None
        with self.assertRaisesRegex(ValueError, "estimate"):
            bq.dry_run_cost_guard("SELECT 1", project_id="demo", client=client)


if __name__ == "__main__":
    unittest.main()
