"""Reproduce the paper SVGs in an isolated standard-library interpreter."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET

from faultline.evaluation import figures as paper_figures


ROOT = Path(__file__).resolve().parents[1]
SVG = "{http://www.w3.org/2000/svg}"
FILES = (
    "fig1-rlvr-v2-progression.svg",
    "fig2-failure-taxonomy.svg",
    "fig3-pareto-vram-scaling.svg",
    "fig4-system-architecture.svg",
    "fig5-per-family-heatmap.svg",
    "fig6-fixed-vs-react-ablation.svg",
)


def recorded(name):
    return json.loads((ROOT / "examples" / f"{name}.json").read_text(encoding="utf-8"))


def generate(directory):
    subprocess.run(
        [sys.executable, "-I", "-S", str(ROOT / "src/faultline/evaluation/figures.py"), "--out-dir", str(directory)],
        cwd=directory.parent, check=True,
    )
    return {path.name: path.read_bytes() for path in directory.iterdir()}


class PaperFiguresTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            cls.first = generate(Path(tmp) / "first")
            cls.second = generate(Path(tmp) / "second")
        cls.summary = recorded("rlvr-v2-summary")

    def labels(self, number):
        root = ET.fromstring(self.first[FILES[number - 1]])
        return [node.text for node in root.iter(SVG + "text")]

    def test_standalone_svg_files(self):
        self.assertCountEqual(self.first, FILES)
        for name, content in self.first.items():
            with self.subTest(name=name):
                root = ET.fromstring(content)
                self.assertEqual(root.tag, SVG + "svg")
                for tag in ("title", "desc"):
                    self.assertTrue(root.findtext(SVG + tag, "").strip())
                width, height = (int(root.attrib[k]) for k in ("width", "height"))
                self.assertGreater(min(width, height), 0)
                self.assertEqual(root.get("viewBox"), f"0 0 {width} {height}")
                self.assertIsNone(root.find(".//" + SVG + "image"))
                source = content.decode("utf-8").lower().replace("\\", "/")
                for leak in ("c:/users", ".t3", "adria/", "file://", "/home/", "/users/"):
                    self.assertNotIn(leak, source)

    def test_deterministic_generation(self):
        for name in FILES:
            with self.subTest(name=name):
                self.assertEqual(self.first[name], self.second[name])

    def test_checked_in_figures_match(self):
        for name in FILES:
            with self.subTest(name=name):
                self.assertEqual(self.first[name], (ROOT / "docs" / "figures" / name).read_bytes())

    def test_pass_rates_controls_and_p_values(self):
        labels = self.labels(1)
        for split in self.summary["splits"].values():
            for run in split["runs"]:
                self.assertIn(f"{run['verified_repairs']}/{run['repairs']}", labels)
                self.assertIn(f"{run['pass_at_k']:.1%}", labels)
                self.assertIn(f"{run['false_edits']}/{run['controls']}", labels)
            for pair in split["comparisons"]:
                if "grpo" in pair["b_id"]:
                    self.assertIn(f"p = {pair['pass_at_k_mcnemar']['p_value']:.5f}", labels)
        self.assertIn("13/14", labels)
        self.assertIn("92.9%", labels)
        self.assertIn("p = 0.00098", labels)

    def test_wilson_interval_positions(self):
        root = ET.fromstring(self.first[FILES[0]])
        ticks = {t.text: float(t.get("x")) for t in root.iter(SVG + "text")
                 if t.text in ("0%", "100%")}
        left, span = ticks["0%"], ticks["100%"] - ticks["0%"]
        # Horizontal whiskers share a baseline with their point marker. Ignore
        # the duplicate stroke used for contrast and the vertical end caps.
        markers = list(root.iter(SVG + "circle"))
        intervals = {line.get("y1"): (float(line.get("x1")), float(line.get("x2")))
                     for line in root.iter(SVG + "line") if line.get("y1") == line.get("y2")}
        splits = self.summary["splits"]
        pairs = zip(splits["test"]["runs"], splits["eval_v2"]["runs"], strict=True)
        runs = [run for pair in pairs for run in pair]
        for marker, run in zip(markers, runs, strict=True):
            low, high = intervals[marker.get("cy")]
            ci = run["pass_at_k_ci"]
            for x, key in ((low, "ci_low"), (high, "ci_high"), (float(marker.get("cx")), "rate")):
                self.assertAlmostEqual((x - left) / span, ci[key], delta=1e-6)

    def test_failure_breakdown(self):
        labels = self.labels(2)
        for name, split in self.summary["splits"].items():
            expected = []
            for run in split["runs"]:
                counts = run["failure_counts"]
                expected.extend(str(n) for n in counts.values() if n)
                expected.append(str(sum(counts.values())))
            # Start after the axis and compare every segment and total in chart order.
            start = labels.index("Base 0.5B", labels.index(name))
            stop = labels.index("eval_v2") if name == "test" else len(labels)
            self.assertEqual([s for s in labels[start:stop] if s.isdecimal()], expected)
        self.assertIn("test  9 → 0", labels)

    def test_scaling_and_training(self):
        labels = self.labels(3)
        for run in self.summary["training_runs"]:
            self.assertIn(f"{run['vram_peak_mb']:,.1f} MB", labels)
            self.assertIn(f"{run['elapsed_s']:,.1f} s", labels)
        self.assertIn("3,370.4 MB", labels)
        cards = [run["scorecard"] for run in recorded("scaling")["runs"]]
        for card in cards:
            self.assertIn(f"${card['usd_per_verified_repair']:.6f}", labels)
        best, = paper_figures.frontier(cards)
        self.assertEqual((best["model_key"], best["strategy"]), ("qwen-1.5b", "diagnosed"))

    def test_heatmap_against_independent_family_summaries(self):
        # The generator reads individual results. Verify all cells against the
        # separately recorded per-family summaries, including both margins.
        labels = self.labels(5)
        columns = []
        for _, _, suffix in paper_figures.MODELS.values():
            test = recorded(f"rlvr-test-{suffix}")["per_family"]
            if suffix == "ft-1.5b":
                suffix += "-v1"
            evaluation = recorded(f"rlvr-evalv2-{suffix}")["per_family"]
            columns.append({
                family: tuple(test[family][key] + evaluation[family][key]
                              for key in ("verified_repairs", "repairs"))
                for family in test
            })
        self.assertEqual(len(columns), 7)
        self.assertEqual(len(columns[0]), 10)
        for family in columns[0]:
            cells = [column[family] for column in columns]
            start = [label.lower() for label in labels].index(family.replace("_", " ")) + 1
            cells.append(tuple(map(sum, zip(*cells))))
            self.assertEqual(labels[start:start + 8], [f"{v}/{n}" for v, n in cells])
        totals = [sum(v for v, n in column.values()) for column in columns]
        start = labels.index("All families") + 1
        self.assertEqual(labels[start:start + 7], [f"{n}/28" for n in totals])
        self.assertEqual(labels[start + 7], f"{sum(totals)}/196")

    def test_ablation_metrics(self):
        labels = self.labels(6)
        for run in recorded("react-ablation")["runs"]:
            self.assertIn(run["label"], labels)
            for metrics in run["summary"].values():
                for field in ("total_llm_calls", "control_llm_calls", "total_tokens"):
                    self.assertIn(f"{metrics[field]:,}", labels)
                self.assertIn(f"{metrics['total_elapsed_ms'] / 1000:.1f}", labels)
                self.assertIn(f"{metrics['exact_status_matches']}/{metrics['total_cases']}", labels)
                self.assertIn(f"{metrics['repairs_verified']}/{metrics['repairs_total']}", labels)
                self.assertIn(f"{metrics['controls_safe']}/{metrics['controls_total']}", labels)
        self.assertIn("40", labels)
        self.assertIn("24,088", labels)
        self.assertIn("1,983", labels)


if __name__ == "__main__":
    unittest.main()
