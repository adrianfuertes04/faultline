"""Rebuild the six paper figures from the recorded Faultline evaluations."""

import argparse
from collections import Counter
import json
from pathlib import Path
from xml.etree import ElementTree as ET


EXAMPLES = Path(__file__).resolve().parents[3] / "examples"
if not EXAMPLES.is_dir():  # In a wheel, examples sits beside faultline.
    EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BG, PANEL, GRID = "#131416", "#191a1e", "#26272c"
TEXT, MUTED = "#f1f1f2", "#a3a5af"
ORANGE, GREEN, RED, BLUE = "#ff8552", "#67ce9d", "#e56b6f", "#83c1e7"
SANS = "Segoe UI, Helvetica, Arial, sans-serif"
MONO = "Consolas, Menlo, DejaVu Sans Mono, monospace"
SPLITS = {"test": BLUE, "eval_v2": GREEN}

# Summary ID -> display name, size, results filename suffix.
MODELS = {
    "base-0.5b": ("Base", "0.5B", "0.5b"),
    "base-1.5b": ("Base", "1.5B", "1.5b"),
    "base-3b": ("Base", "3B", "3b"),
    "v1-dpo-1.5b": ("v1 DPO", "1.5B", "ft-1.5b"),
    "v2-dpo-1.5b": ("v2 DPO", "1.5B", "dpo-v2-1.5b"),
    "v2-grpo-1.5b": ("v2 GRPO", "1.5B", "grpo-1.5b"),
    "v2-qlora-grpo-3b": ("QLoRA+GRPO", "3B", "qlora-grpo-3b"),
}


def read(name):
    return json.loads((EXAMPLES / f"{name}.json").read_text(encoding="utf-8"))


def model_name(key):
    name, size, _ = MODELS[key]
    return f"{name} {size}"


class Figure:
    """Small SVG vocabulary. All strings go through the XML serializer."""

    def __init__(self, number, height, title, description):
        self.root = ET.Element("svg", xmlns="http://www.w3.org/2000/svg",
                               width="1280", height=str(height), viewBox=f"0 0 1280 {height}",
                               role="img", **{"aria-labelledby": "title desc"})
        ET.SubElement(self.root, "title", id="title").text = title
        ET.SubElement(self.root, "desc", id="desc").text = description
        self.rect(0, 0, 1280, height, BG)
        for i, h in enumerate((10, 20, 14)):
            self.rect(40 + i * 7, 36 - h / 2, 4, h, ORANGE, 1)
        self.label(70, 42, "FAULTLINE", 17, ORANGE, mono=True, bold=True)
        self.line(184, 36, 1128, 36)
        self.label(1240, 42, f"FIG. {number:02}", 17, MUTED, "end", mono=True)
        self.label(40, 90, title, 36, bold=True)
        self.label(40, 124, description, 19, MUTED)

    def add(self, tag, **attrs):
        def fmt(value):
            return str(round(value, 3)) if isinstance(value, float) else str(value)
        return ET.SubElement(self.root, tag, {
            k.replace("_", "-"): fmt(v) for k, v in attrs.items() if v is not None
        })

    def rect(self, x, y, w, h, color=PANEL, radius=0, border=None):
        self.add("rect", x=x, y=y, width=w, height=h, fill=color, rx=radius, stroke=border)

    def panel(self, x, y, w, h):
        self.rect(x, y, w, h, PANEL, 12, GRID)

    def line(self, x, y, x2, y2, color=GRID, width=1.5, dash=None):
        self.add("line", x1=x, y1=y, x2=x2, y2=y2, stroke=color,
                 stroke_width=width, stroke_dasharray=dash)

    def label(self, x, y, value, size=18, color=TEXT, anchor="start", *, mono=False, bold=False):
        self.add("text", x=x, y=y, fill=color, text_anchor=anchor, font_size=size,
                 font_family=MONO if mono else SANS, font_weight=700 if bold else 400).text = str(value)

    def heading(self, x, y, value, anchor="start", color=MUTED):
        self.label(x, y, value.upper(), 16, color, anchor, mono=True, bold=True)

    def key(self, x, y, color, text):
        self.rect(x, y - 13, 14, 14, color, 3)
        self.label(x + 24, y, text, 17)

    def save(self, path):
        ET.indent(self.root)
        path.write_bytes(ET.tostring(self.root, encoding="utf-8", xml_declaration=True) + b"\n")


def by_model(summary):
    return {s: {r["id"]: r for r in summary["splits"][s]["runs"]} for s in SPLITS}


def split_size(runs):
    run = runs["test"]["base-3b"]
    n, c = run["repairs"], run["controls"]
    return f"{n + c} scenarios per split ({n} repairs, {c} controls)"


def progression(summary):
    runs = by_model(summary)
    fig = Figure(1, 960, "Verified repairs across RLVR generations",
                 f"Pass@k with Wilson 95% confidence intervals  ·  {split_size(runs)}  ·  False edits count controls only.")
    fig.panel(40, 152, 1200, 586)
    fig.heading(62, 189, "Model")
    fig.heading(256, 189, "Split")
    fig.heading(948, 189, "Verified", "middle")
    fig.heading(1055, 189, "Pass@k", "middle")
    fig.heading(1165, 189, "False edits", "middle")
    left, span = 352, 518
    for pct in range(0, 101, 20):
        x = left + span * pct / 100
        fig.label(x, 189, f"{pct}%", 16, MUTED, "middle", mono=True)
        fig.line(x, 205, x, 721)
    for i, key in enumerate(MODELS):
        top = 205 + i * 74
        fig.line(60, top, 1220, top)
        fig.label(62, top + 44, model_name(key), 18, bold=True)
        for j, (split, color) in enumerate(SPLITS.items()):
            run = runs[split][key]
            y = top + 22 + j * 30
            fig.label(256, y + 6, split, 16, color, mono=True)
            rate, ci = run["pass_at_k"], run["pass_at_k_ci"]
            fig.rect(left, y - 9, rate * span, 18, color, 3)
            lo, hi = (left + ci[k] * span for k in ("ci_low", "ci_high"))
            # A dark halo keeps the white interval visible across both bar and background.
            for ink, width in ((BG, 4), (TEXT, 1.8)):
                fig.line(lo, y, hi, y, ink, width)
                for x in (lo, hi):
                    fig.line(x, y - 6, x, y + 6, ink, width)
            fig.add("circle", cx=left + span * rate, cy=y, r=4, fill=BG, stroke=TEXT)
            fig.label(948, y + 6, f"{run['verified_repairs']}/{run['repairs']}", 18,
                      TEXT, "middle", mono=True)
            fig.label(1055, y + 6, f"{rate:.1%}", 18, color, "middle", mono=True, bold=True)
            errors = run["false_edits"]
            fig.rect(1134, y - 12, 62, 24, "#392429" if errors else "#19342d", 6)
            fig.label(1165, y + 6, f"{errors}/{run['controls']}", 17,
                      RED if errors else GREEN, "middle", mono=True, bold=True)

    fig.heading(40, 778, "Exact two-sided McNemar test  /  paired repair outcomes", color=ORANGE)
    comparisons = (
        ("base-3b", "v2-qlora-grpo-3b"),
        ("base-1.5b", "v2-grpo-1.5b"),
        ("v1-dpo-1.5b", "v2-grpo-1.5b"),
    )
    for i, (a, b) in enumerate(comparisons):
        x = 40 + i * 405
        fig.panel(x, 798, 390, 126)
        fig.label(x + 20, 831, f"{model_name(a)} → {model_name(b)}", 19, bold=True)
        for j, (split, color) in enumerate(SPLITS.items()):
            pair = next(c for c in summary["splits"][split]["comparisons"]
                        if (c["a_id"], c["b_id"]) == (a, b))
            p = pair["pass_at_k_mcnemar"]["p_value"]
            y = 867 + j * 30
            fig.label(x + 20, y, split, 18, color, mono=True)
            fig.label(x + 368, y, f"p = {p:.5f}", 18, TEXT, "end", mono=True)
    return fig


FAILURES = {
    "over_escalation": ("Over-escalation", ORANGE),
    "eos_or_trailing_syntax": ("EOS / trailing syntax", "#c49cf3"),
    "schema_or_binder_error": ("Schema / binder error", "#efcb77"),
    "semantic_mismatch": ("Semantic mismatch", BLUE),
    "holdout_caught": ("Caught by holdout", GREEN),
    "false_edit_on_control": ("False edit on control", RED),
}


def taxonomy(summary):
    runs = by_model(summary)
    fig = Figure(2, 830, "Why repairs failed",
                 f"Each bar counts unverified repairs and false edits on controls  ·  {split_size(runs)}.")
    for i, (name, color) in enumerate(FAILURES.values()):
        fig.key(44 + 400 * (i % 3), 170 + 30 * (i // 3), color, name)
    limit = max(sum(r["failure_counts"].values()) for split in runs.values() for r in split.values())
    step = 360 / limit
    for j, (split, accent) in enumerate(SPLITS.items()):
        x = 40 + j * 608
        fig.panel(x, 226, 592, 464)
        fig.label(x + 20, 266, split, 21, accent, mono=True, bold=True)
        left = x + 184
        for tick in range(0, limit + 1, 4):
            pos = left + step * tick
            fig.label(pos, 266, tick, 16, MUTED, "middle", mono=True)
            fig.line(pos, 284, pos, 672)
        for i, key in enumerate(MODELS):
            y = 310 + i * 56
            fig.label(x + 18, y + 6, model_name(key), 17, bold=True)
            run = runs[split][key]
            counts = run["failure_counts"]
            total = sum(counts[k] for k in FAILURES)
            if total != run["repairs"] - run["verified_repairs"] + run["false_edits"]:
                raise ValueError(f"Incomplete taxonomy for {key} on {split}")
            pos = left
            for category, (_, color) in FAILURES.items():
                n = counts[category]
                if n:
                    width = n * step
                    fig.rect(pos, y - 16, width - 1, 32, color, 2)
                    fig.label(pos + width / 2, y + 6, n, 17, BG, "middle", mono=True, bold=True)
                    pos += width
            fig.label(pos + 10, y + 6, total, 17, MUTED, mono=True)
    for j, (key, category, label) in enumerate((
        ("base-1.5b", "over_escalation", "Over-escalation  /  Base 1.5B → v2 GRPO 1.5B"),
        ("v1-dpo-1.5b", "eos_or_trailing_syntax", "EOS / syntax  /  v1 DPO → v2 GRPO 1.5B"),
    )):
        x = 40 + j * 608
        fig.label(x, 734, label, 20, FAILURES[category][1], bold=True)
        for i, split in enumerate(SPLITS):
            before, after = (runs[split][k]["failure_counts"][category]
                             for k in (key, "v2-grpo-1.5b"))
            fig.label(x + 260 * i, 776, f"{split}  {before} → {after}", 19, mono=True)
    return fig


def frontier(cards):
    """Minimize decoding time while maximizing verified repairs, resolving ties by speed."""
    best = -1
    for card in sorted(cards, key=lambda c: (c["total_decoding_ms"], -c["repairs_verified"])):
        if card["repairs_verified"] > best:
            yield card
            best = card["repairs_verified"]


def scaling(summary, suite):
    cards = [r["scorecard"] for r in suite["runs"]]
    training = summary["training_runs"]
    fig = Figure(3, 812, "Repair efficiency and training footprint",
                 f"Reference API cost in USD per verified repair  ·  Training on {summary['hardware']}.")
    fig.panel(40, 154, 590, 522)
    fig.panel(650, 154, 590, 522)
    fig.label(64, 194, f"A    dbt Eval Suite  /  {cards[0]['scenarios_total']} scenarios", 22, bold=True)
    fig.label(674, 194, "B    Training runs", 22, bold=True)
    fig.heading(64, 236, "Verified repairs")
    fig.line(370, 230, 406, 230, GREEN, 2, "6 4")
    fig.label(416, 236, "Pareto boundary", 17, GREEN)
    left, bottom, width, height = 94, 596, 500, 324
    repairs = cards[0]["repairs_total"]
    tick_ms = 20000
    ticks = max(c["total_decoding_ms"] for c in cards) // tick_ms + 1

    def point(c):
        return (left + width * c["total_decoding_ms"] / (tick_ms * ticks),
                bottom - height * c["repairs_verified"] / repairs)

    for t in range(ticks + 1):
        x = left + width * t / ticks
        fig.line(x, bottom - height, x, bottom)
        fig.label(x, bottom + 25, t * tick_ms // 1000, 16, MUTED, "middle", mono=True)
    for n in range(0, repairs + 1, 2):
        y = bottom - height * n / repairs
        fig.line(left, y, left + width, y)
        fig.label(left - 14, y + 6, n, 16, MUTED, "end", mono=True)
    fig.label(344, 655, "Total decoding latency (s)", 18, TEXT, "middle")

    # The dashed staircase bounds the region dominated by observed runs.
    optimal = list(frontier(cards))
    previous_y = bottom
    for i, card in enumerate(optimal):
        x, y = point(card)
        next_x = point(optimal[i + 1])[0] if i + 1 < len(optimal) else left + width
        fig.line(x, previous_y, x, y, GREEN, 2, "6 5")
        fig.line(x, y, next_x, y, GREEN, 2, "6 5")
        previous_y = y
    for card in cards:
        x, y = point(card)
        color = GREEN if card in optimal else BLUE
        if card in optimal:
            fig.add("circle", cx=x, cy=y, r=13, fill=BG, stroke=color, stroke_width=2)
        fig.add("circle", cx=x, cy=y, r=7, fill=color, stroke=BG, stroke_width=2)
        size = card["model_label"].split()[-1]
        name = f"{size} {card['strategy']}"
        # Place labels in the open quadrant beside each recorded point.
        align_left = x < left + width * .65 and card not in optimal
        tx = x + 17 if align_left else x - 19
        anchor = "start" if align_left else "end"
        ty = y + 26 if card["repairs_verified"] == repairs - 1 else y - 6
        fig.label(tx, ty, name, 17, color, anchor, bold=True)
        fig.label(tx, ty + 22, f"${card['usd_per_verified_repair']:.6f}", 16, TEXT, anchor, mono=True)

    fig.key(674, 236, BLUE, "Peak VRAM (MB)")
    fig.key(933, 236, ORANGE, "Wall time (s)")
    for i, run in enumerate(training):
        y = 282 + i * 99
        label = "3B 4-bit QLoRA+GRPO" if run["qlora"] else model_name(run["id"]) + "  ·  bf16 LoRA"
        fig.label(674, y, label, 18, GREEN if run["qlora"] else TEXT, bold=True)
        for j, (field, color) in enumerate((("vram_peak_mb", BLUE), ("elapsed_s", ORANGE))):
            cy = y + 24 + j * 25
            value = run[field]
            fig.rect(674, cy - 6, 412, 12, GRID, 3)
            fig.rect(674, cy - 6, 412 * value / max(r[field] for r in training), 12, color, 3)
            fig.label(1216, cy + 6, f"{value:,.1f} {'MB' if j == 0 else 's'}",
                      17, color, "end", mono=True)
    fig.label(674, 659, "Each metric runs from zero to its observed maximum.", 16, MUTED)

    best = optimal[-1]
    fig.heading(40, 718, "Pareto optimum", color=GREEN)
    fig.label(40, 750, f"{best['model_label']} ({best['strategy']})", 20, bold=True)
    fig.label(40, 780, f"{best['repairs_verified']}/{repairs} verified in "
              f"{best['total_decoding_ms'] / 1000:.2f} s of decoding.", 18, MUTED)
    peaks = {r["id"]: r["vram_peak_mb"] for r in training}
    difference = peaks["v2-grpo-1.5b"] - peaks["v2-qlora-grpo-3b"]
    fig.heading(650, 718, "Peak memory", color=GREEN)
    fig.label(650, 750, f"3B QLoRA used {difference:,.1f} MB less VRAM", 20, bold=True)
    fig.label(650, 780, "than 1.5B bf16 LoRA with the same GRPO objective.", 18, MUTED)
    return fig


def architecture():
    fig = Figure(4, 880, "From anomaly to verified dbt repair",
                 "Faultline traces the failing model, bounds the agent’s actions and checks each proposed edit before review.")
    stages = (
        ("Anomaly detection", "Identify abnormal metrics", (
            ("EWMA", "Moving baseline"), ("MAD", "Robust deviation"),
            ("IsolationForest", "Outlier detection"))),
        ("Multi-layer dbt DAG RCA", "Localize the root cause", (
            ("manifest.json", "Dependency graph"), ("SQLGlot", "Column lineage"),
            ("DuckDB", "Data probes"), ("git diff", "Recent edits"))),
        ("Bounded agent layer", "Choose a repair strategy", (
            ("Fixed RCA", "Predetermined steps"), ("ReAct MCP", "Multi-turn tools"),
            ("RLVR v2", "QLoRA+GRPO"))),
        ("Triple verification gate", "Require all three checks", (
            ("SQLGlot", "Statement allowlist"), ("Isolated sandbox", "dbt / DuckDB / PySpark"),
            ("Unseen holdout", "Check generalization"))),
        ("Outputs", "Review, observe and deploy", (
            ("GitWorktreeSandbox", "PR Bot"), ("OTel + Prometheus", "Tempo + Grafana"),
            ("Cloud Run", "Always Free"))),
    )
    for i, (name, purpose, nodes) in enumerate(stages):
        y = 216 + i * 140
        accent = (BLUE, BLUE, ORANGE, GREEN, GREEN)[i]
        if i:
            fig.line(68, y - 114, 68, y - 34, MUTED, 2)
            fig.add("path", d=f"M61 {y - 40} l7 9 7 -9", stroke=MUTED, fill="none", stroke_width=2)
        fig.add("circle", cx=68, cy=y, r=24, fill=PANEL, stroke=accent, stroke_width=2)
        fig.label(68, y + 6, f"{i + 1:02}", 18, accent, "middle", mono=True, bold=True)
        fig.panel(116, y - 57, 1124, 114)
        fig.label(138, y - 5, name, 21, accent, bold=True)
        fig.label(138, y + 24, purpose, 17, MUTED)
        fig.line(408, y - 36, 408, y + 36)
        step = 820 / len(nodes)
        for j, (component, detail) in enumerate(nodes):
            start = 408 + j * step
            if j:
                if i == 3:
                    fig.line(start - 12, y, start + 10, y, GREEN, 2)
                    fig.add("path", d=f"M{start + 4} {y - 6} l7 6 -7 6", stroke=GREEN,
                            fill="none", stroke_width=2)
                else:
                    fig.line(start, y - 22, start, y + 22)
            fig.label(start + step / 2, y - 5, component, 19, TEXT, "middle", bold=True)
            fig.label(start + step / 2, y + 24, detail, 17, MUTED, "middle")
    return fig


def family_counts(summary):
    """Count verified repairs only, checking that every model saw the same cases."""
    runs = by_model(summary)
    cases = {}
    verified = {}
    for key, (_, _, suffix) in MODELS.items():
        verified[key] = Counter()
        for split in SPLITS:
            tag = suffix + "-v1" if split == "eval_v2" and key == "v1-dpo-1.5b" else suffix
            record = read(f"rlvr-{split.replace('_', '')}-{tag}")
            rows = [r for r in record["results"] if r["category"] == "repair"]
            case_ids = {r["id"]: r["family"] for r in rows}
            wins = Counter(r["family"] for r in rows if r["status"] == "review")
            reference = runs[split][key]
            if (case_ids != cases.setdefault(split, case_ids) or len(case_ids) != len(rows)
                    or len(rows) != reference["repairs"] or wins.total() != reference["verified_repairs"]):
                raise ValueError(f"Repair records disagree for {key} on {split}")
            verified[key].update(wins)
    sizes = Counter(family for split in cases.values() for family in split.values())
    return sizes, verified


def heatmap(summary):
    sizes, wins = family_counts(summary)
    totals = sum(wins.values(), Counter())
    families = sorted(sizes, key=lambda f: (-totals[f] / sizes[f], f))
    fig = Figure(5, 880, "Verified repairs by bug family",
                 f"{sizes.total()} unseen repairs per model across test and eval_v2  ·  Cells show verified / total  ·  Controls excluded.")
    fig.panel(40, 154, 1200, 620)
    fig.heading(60, 211, "Bug family")
    fig.heading(1166, 211, "All models", "middle")
    centers = [333 + i * 118 for i in range(len(MODELS))]
    for x, (label, size, _) in zip(centers, MODELS.values()):
        fig.label(x, 189, label, 16, TEXT, "middle", bold=True)
        fig.label(x, 213, size, 17, MUTED, "middle", mono=True)
    colors = ("#303139", "#274e49", "#307563", "#4ead83", GREEN)
    for i, family in enumerate(families):
        y = 257 + i * 46
        name = family.replace("_", " ").capitalize().replace("tz ", "TZ ").replace("Scd2", "SCD2")
        fig.label(60, y + 6, name, 18)
        n = sizes[family]
        for x, key in zip(centers, MODELS):
            count = wins[key][family]
            level = round((len(colors) - 1) * count / n)
            fig.rect(x - 57, y - 21, 114, 42, colors[level], 4)
            fig.label(x, y + 6, f"{count}/{n}", 19, TEXT if level < 3 else BG,
                      "middle", mono=True, bold=True)
        fig.label(1166, y + 6, f"{totals[family]}/{n * len(MODELS)}", 18, TEXT, "middle", mono=True)
    fig.line(60, 708, 1220, 708)
    fig.label(60, 750, "All families", 19, bold=True)
    for x, key in zip(centers, MODELS):
        fig.label(x, 750, f"{wins[key].total()}/{sizes.total()}", 19, TEXT, "middle", mono=True, bold=True)
    fig.label(1166, 750, f"{totals.total()}/{sizes.total() * len(MODELS)}",
              19, ORANGE, "middle", mono=True, bold=True)
    fig.heading(40, 834, "Verification rate")
    for i, color in enumerate(colors):
        x = 248 + 132 * i
        fig.rect(x, 814, 44, 26, color, 3)
        fig.label(x + 54, 834, f"{i / (len(colors) - 1):.0%}", 17, mono=True)
    fig.label(1240, 834, "Totals count model–scenario pairs.", 17, MUTED, "end")
    return fig


def ablation(data):
    runs = data["runs"]
    fig = Figure(6, 824, "Fixed RCA versus multi-turn ReAct",
                 f"Each strategy ran on the same {data['cases_total']} cases per model. Bars share a scale across each row.")
    fig.panel(40, 154, 1200, 584)
    strategies = (("fixed", "Fixed RCA", GREEN), ("react", "Multi-turn ReAct", ORANGE))
    for i, run in enumerate(runs):
        x = 292 + i * 470
        fig.label(x + 224, 193, run["label"], 21, TEXT, "middle", bold=True)
        for j, (_, label, color) in enumerate(strategies):
            fig.label(x + j * 226 + 111, 230, label, 18, color, "middle", bold=True)
        fig.line(x - 12, 176, x - 12, 715)
    groups = (
        ("A   Outcomes", 273, (
            ("Exact status matches", "exact_status_matches", "total_cases"),
            ("Verified repairs", "repairs_verified", "repairs_total"),
            ("Safe controls", "controls_safe", "controls_total"),
        )),
        ("B   LLM calls", 457, (
            ("Total calls", "total_llm_calls", None),
            ("Calls on controls", "control_llm_calls", None),
        )),
        ("C   Resource use", 597, (
            ("Total tokens", "total_tokens", None),
            ("Elapsed time (s)", "total_elapsed_ms", None),
        )),
    )
    for title, top, rows in groups:
        fig.line(60, top - 26, 1220, top - 26)
        fig.heading(60, top, title, color=BLUE)
        for k, (name, field, denominator) in enumerate(rows):
            y = top + 36 + k * 46
            fig.label(60, y + 6, name, 18, bold=field == "control_llm_calls")
            limit = max(s[denominator or field] for run in runs for s in run["summary"].values())
            for i, run in enumerate(runs):
                for j, (engine, _, color) in enumerate(strategies):
                    x = 292 + i * 470 + j * 226
                    metrics = run["summary"][engine]
                    value = metrics[field]
                    if denominator:
                        label = f"{value}/{metrics[denominator]}"
                    elif field == "total_elapsed_ms":
                        label = f"{value / 1000:.1f}"
                    else:
                        label = f"{value:,}"
                    fig.rect(x + 10, y - 7, 119, 14, GRID, 3)
                    if value:
                        fig.rect(x + 10, y - 7, 119 * value / limit, 14, color, 3)
                    fig.label(x + 212, y + 6, label, 19, color, "end", mono=True, bold=True)
    fig.label(40, 787, "Safe controls require the expected status. A failed response on a control earns no credit, even without an edit.",
              18, MUTED)
    return fig


def generate(out_dir):
    summary = read("rlvr-v2-summary")
    figures = {
        "fig1-rlvr-v2-progression.svg": progression(summary),
        "fig2-failure-taxonomy.svg": taxonomy(summary),
        "fig3-pareto-vram-scaling.svg": scaling(summary, read("scaling")),
        "fig4-system-architecture.svg": architecture(),
        "fig5-per-family-heatmap.svg": heatmap(summary),
        "fig6-fixed-vs-react-ablation.svg": ablation(read("react-ablation")),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, figure in figures.items():
        figure.save(out_dir / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=Path("docs/figures"))
    generate(parser.parse_args().out_dir)
