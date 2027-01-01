"""Paired scenario-level statistics for saved Faultline reports. All deltas are B minus A."""
import argparse
from collections.abc import Sequence
import json
import math
from pathlib import Path
import random
import re
from statistics import fmean


def wilson_ci(successes: int, total: int, z: float = 1.959963984540054) -> dict:
    """Wilson score interval without continuity correction. Empty rates are undefined."""
    if not isinstance(total, int) or not isinstance(successes, int) or not 0 <= successes <= total:
        raise ValueError("Expected integer counts with 0 <= successes <= total")
    if not math.isfinite(z) or z <= 0:
        raise ValueError("z must be positive and finite")
    result = dict(successes=successes, total=total, rate=None, ci_low=None, ci_high=None)
    if total:
        rate = successes / total
        center = successes + z * z / 2
        half = z * math.sqrt(successes * (1 - rate) + z * z / 4)
        scale = total + z * z
        result.update(rate=rate, ci_low=(center - half) / scale if successes else 0.0,
                      ci_high=(center + half) / scale if successes < total else 1.0)
    return result


def exact_mcnemar_test(a_outcomes: Sequence[bool], b_outcomes: Sequence[bool]) -> dict:
    """Exact two-sided conditional binomial test on the discordant pairs."""
    n = len(a_outcomes)
    if n != len(b_outcomes):
        raise ValueError("Paired outcomes must have equal lengths")
    both = sum(bool(a and b) for a, b in zip(a_outcomes, b_outcomes))
    a_only = sum(map(bool, a_outcomes)) - both
    b_only = sum(map(bool, b_outcomes)) - both
    discordant = a_only + b_only
    # Keep both numerator and denominator integral until division, even for n > 1024.
    tail = sum(math.comb(discordant, k) for k in range(min(a_only, b_only) + 1))
    return dict(n=n, both_pass=both, a_only=a_only, b_only=b_only,
                both_fail=n - both - discordant, discordant=discordant,
                delta=(b_only - a_only) / n if n else None,
                p_value=min(1.0, (2 * tail) / (1 << discordant)),
                odds_ratio=b_only / a_only if a_only else None)


def _percentile(ordered, probability):
    index = (len(ordered) - 1) * probability
    lo = math.floor(index)
    return ordered[lo] + (ordered[math.ceil(index)] - ordered[lo]) * (index - lo)


def paired_bootstrap_ci(a_values: Sequence[float], b_values: Sequence[float], *,
                        n_resamples: int = 10000, alpha: float = 0.05, seed: int = 42) -> dict:
    """Percentile CI on paired means. The bootstrap p estimate doubles the smaller
    empirical tail at zero (ties included). Use McNemar for exact binary inference.
    """
    n = len(a_values)
    if n != len(b_values):
        raise ValueError("Paired values must have equal lengths")
    if not isinstance(n_resamples, int) or n_resamples < 1 or not 0 < alpha < 1:
        raise ValueError("Expected positive n_resamples and 0 < alpha < 1")
    if not n:
        return dict(n=0, n_resamples=n_resamples, mean_a=None, mean_b=None,
                    delta=None, ci_low=None, ci_high=None, p_value_two_sided=None)
    diffs = [b - a for a, b in zip(a_values, b_values)]
    if not all(map(math.isfinite, diffs)):
        raise ValueError("Paired differences must be finite")
    rng = random.Random(seed)
    means = sorted(fmean(rng.choices(diffs, k=n)) for _ in range(n_resamples))
    tail = min(sum(x <= 0 for x in means), sum(x >= 0 for x in means))
    return dict(n=n, n_resamples=n_resamples, mean_a=fmean(a_values), mean_b=fmean(b_values),
                delta=fmean(diffs), ci_low=_percentile(means, alpha / 2),
                ci_high=_percentile(means, 1 - alpha / 2),
                p_value_two_sided=min(1.0, 2 * tail / n_resamples))


_BUCKETS = ("over_escalation", "eos_or_trailing_syntax", "schema_or_binder_error",
            "semantic_mismatch", "holdout_caught", "false_edit_on_control", "other")
_SCHEMA = re.compile(
    r"binder|conversion error|catalog error|missing column|unknown column|no such column|"
    r"does not have a column|column .*?(?:not found|does not exist)|unknown ref|out-of-scope table", re.I)
_SYNTAX = re.compile(
    r"syntax|parser error|parse error|validation|invalid expression|unexpected|multiple .*?where|"
    r"comment|delimiter|unsupported sql|trailing|forbidden|expected .*(?:sql|select)|"
    r"table must be|cte shadows|unresolved table scope|must use all scenario seeds|"
    r"required keyword|expecting |tokenizing", re.I)


def _false_edit(row):
    return row["status"] == "review" or any(a.get("action") == "sql" for a in row.get("attempts", []))


def _failure(row):
    """Use the terminal decision and final attempt so each failed scenario counts once."""
    attempts = row.get("attempts", [])
    last = attempts[-1] if attempts else {}
    errors = last.get("errors") or row.get("errors") or {}
    detail = (last.get("reason") or last.get("feedback") or last.get("error")
              or row.get("feedback") or row.get("error") or errors.get("validation")
              or errors.get("initial") or errors.get("holdout") or "")
    detail = re.sub(r"\x1b\[[0-9;]*m", "", detail).strip()
    if row["category"] != "repair":
        return "false_edit_on_control", "SQL proposed on a control"
    if row.get("holdout_caught"):
        return "holdout_caught", errors.get("holdout") or "Passed initial verification only"
    if row["status"] == "escalate":
        return "over_escalation", detail or "Escalated a repair"
    if _SCHEMA.search(detail):
        return "schema_or_binder_error", detail
    if errors.get("validation") or _SYNTAX.search(detail):
        return "eos_or_trailing_syntax", detail
    if re.search(r"output (rows|columns) differ", detail, re.I):
        return "semantic_mismatch", detail
    return "other", detail or "No verifier feedback"


def diagnose_failures(report: dict) -> dict:
    counts = dict.fromkeys(_BUCKETS, 0)
    cases = []
    repairs = verified = 0
    for row in report["results"]:
        if row["category"] == "repair":
            repairs += 1
            if row["status"] == "review":
                verified += 1
                continue
        elif not _false_edit(row):
            continue
        bucket, detail = _failure(row)
        counts[bucket] += 1
        cases.append(dict(id=row["id"], family=row.get("family"), category=row["category"],
                          status=row["status"], bucket=bucket, detail=detail))
    return dict(total_repairs=repairs, verified_repairs=verified, missed_repairs=repairs - verified,
                false_edits=counts["false_edit_on_control"], counts=counts, cases=cases)


def _index(report):
    rows = {}
    for row in report["results"]:
        key = row.get("id")
        if not key or key in rows:
            raise ValueError(f"Missing or duplicate scenario ID: {key!r}")
        rows[key] = row
    return rows


def _metrics(rows):
    # Recompute outcomes from trajectories, ignoring any stale aggregate fields.
    repairs = [r for r in rows if r["category"] == "repair"]
    controls = [r for r in rows if r["category"] != "repair"]
    return dict(pass_at_1=[r["status"] == "review" and len(r.get("attempts", [])) == 1 for r in repairs],
                pass_at_k=[r["status"] == "review" for r in repairs],
                false_edit_rate=[_false_edit(r) for r in controls],
                mean_reward=[r["reward"] for r in rows])


def _intervals(metrics):
    return {name: wilson_ci(sum(values), len(values)) for name, values in metrics.items()
            if name != "mean_reward"}


def _is_ft(report):
    model = report.get("model")
    return bool(report.get("adapter") or report.get("adapter_path")
                or (isinstance(model, dict) and model.get("adapter"))
                or report.get("variant") == "ft" or report.get("is_ft")
                or re.search(r"(?:^|[-_ ])ft(?:$|[-_ ])", report.get("label") or "", re.I))


def _label(report):
    return (report.get("label") or report.get("run_id") or
            report.get("model_key", "model") + ("-ft" if _is_ft(report) else "-base"))


def compare_eval_reports(report_a: dict, report_b: dict, *, label_a: str | None = None,
                         label_b: str | None = None, n_resamples: int = 10000, seed: int = 42) -> dict:
    """Pair rows by unique scenario ID, preserving A's order for seeded resampling."""
    for field in ("split", "max_attempts"):
        if report_a.get(field) is None or report_a[field] != report_b.get(field):
            raise ValueError(f"Missing or mismatched {field}")
    left, right = _index(report_a), _index(report_b)
    if left.keys() != right.keys():
        raise ValueError(f"Mismatched scenario IDs: {sorted(left.keys() ^ right.keys())}")
    for key in left:
        if left[key]["category"] != right[key]["category"]:
            raise ValueError(f"Mismatched category for scenario {key}")
    aligned_b = [right[key] for key in left]
    a = _metrics(list(left.values()))
    b = _metrics(aligned_b)
    tests = {name: exact_mcnemar_test(a[name], b[name]) for name in ("pass_at_k", "pass_at_1")}
    tests["reward_eq_1"] = exact_mcnemar_test([x == 1.0 for x in a["mean_reward"]],
                                             [x == 1.0 for x in b["mean_reward"]])
    bootstrap = {name: paired_bootstrap_ci(a[name], b[name], n_resamples=n_resamples, seed=seed)
                 for name in a}
    return dict(split=report_a["split"], max_attempts=report_a["max_attempts"], scenarios=len(left),
                label_a=label_a or _label(report_a), label_b=label_b or _label(report_b), seed=seed,
                wilson={"a": _intervals(a), "b": _intervals(b)}, mcnemar=tests, bootstrap=bootstrap,
                failures={"a": diagnose_failures(report_a), "b": diagnose_failures({"results": aligned_b})})


def summarize_suite_runs(runs: list[dict], *, baseline_map: dict[str, str] | None = None,
                         n_resamples: int = 5000, seed: int = 42) -> dict:
    """Rank reports or {label, report} entries. baseline_map maps candidate label to baseline label.

    Otherwise match fine-tuned runs to a unique base with the same model, strategy,
    split and attempt budget. Avoid pooling different splits or guessing between baselines.
    """
    reports, leaderboard, groups = {}, [], {}
    for run in runs:
        report = run.get("report", run)
        label = run.get("label") or run.get("run_id") or _label(report)
        if label in reports:
            raise ValueError(f"Duplicate run label: {label}")
        reports[label] = report
        metrics = _metrics(list(_index(report).values()))
        intervals = _intervals(metrics)
        failures = diagnose_failures(report)
        key = report.get("model_key")
        split, attempts = report["split"], report["max_attempts"]
        if key:
            bases, tuned = groups.setdefault((key, split, attempts, report.get("strategy")), ([], []))
            if _is_ft(report) or _is_ft(run):
                tuned.append(label)
            else:
                bases.append(label)
        rewards = metrics["mean_reward"]
        leaderboard.append(dict(label=label, model_key=key, split=split, max_attempts=attempts,
                                scenarios=len(rewards), mean_reward=fmean(rewards) if rewards else None,
                                **{name: ci["rate"] for name, ci in intervals.items()},
                                wilson=intervals, failures=failures["counts"]))
    leaderboard.sort(key=lambda r: (r["split"], r["max_attempts"], -(r["pass_at_k"] or 0),
                                    -(r["mean_reward"] or 0), r["label"]))
    if baseline_map is None:
        baseline_map = {}
        for bases, tuned in groups.values():
            if len(bases) > 1 and tuned:
                raise ValueError("Multiple matching base runs, specify baseline_map")
            if bases:
                baseline_map.update({label: bases[0] for label in tuned})
    comparisons = []
    for candidate, baseline in baseline_map.items():
        if candidate not in reports or baseline not in reports:
            raise ValueError(f"Unknown comparison label: {baseline} vs {candidate}")
        result = compare_eval_reports(reports[baseline], reports[candidate], label_a=baseline,
                                      label_b=candidate, n_resamples=n_resamples, seed=seed)
        # Intervals and failure counts are already included once per run.
        comparisons.append({key: value for key, value in result.items() if key not in ("wilson", "failures")})
    return dict(leaderboard=leaderboard, comparisons=comparisons)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--compare", nargs=2, type=Path, metavar=("A", "B"))
    action.add_argument("--diagnose", type=Path, metavar="REPORT")
    action.add_argument("--summarize", nargs="+", type=Path, metavar="REPORT")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    def load(path):
        return json.loads(path.read_text(encoding="utf-8-sig"))

    try:
        if args.compare:
            result = compare_eval_reports(*map(load, args.compare))
        elif args.diagnose:
            result = diagnose_failures(load(args.diagnose))
        else:
            result = summarize_suite_runs([load(path) for path in args.summarize])
        output = json.dumps(result, indent=2, allow_nan=False)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output + "\n", encoding="utf-8")
        else:
            print(output)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
