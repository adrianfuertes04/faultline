"""Investigate a failing dbt model and verify a local LLM patch in a disposable project."""
import argparse
import difflib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import TypedDict

import duckdb
import sqlglot
from sqlglot import exp

from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT
PROJECT = ROOT / "warehouse"
MODEL = Path("models/channel_revenue.sql")
RECORDING = ROOT / "examples/checkout.json"
SEEDS = {"orders", "payments"}


def inspect_build(project):
    target = project / "target"
    nodes = json.loads((target / "manifest.json").read_text(encoding="utf-8"))["nodes"]
    results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))["results"]
    tests = {}
    suspects = set()
    for result in results:
        key = result["unique_id"]
        if result["status"] not in {"pass", "fail", "success"}:
            raise RuntimeError(f"Incomplete dbt build: {key}")
        if key.startswith("test."):
            tests[nodes[key]["name"]] = result["failures"] or 0
            if result["status"] == "fail":
                parents = nodes[key]["depends_on"]["nodes"]
                suspects.update(p for p in parents if p.startswith("model."))
    expected = {"bookings_reconcile", "payments_reconcile", "one_row_per_channel"}
    if not expected.issubset(tests) or len(tests) != 9:
        raise RuntimeError("Missing checkout tests")
    if any(tests.values()) and suspects != {"model.checkout.channel_revenue"}:
        raise RuntimeError("Ambiguous failure or broken source. Do not edit the model.")
    with duckdb.connect(str(project / "lab.duckdb"), read_only=True) as db:
        revenue = db.execute("SELECT SUM(booked_cents), SUM(paid_cents) FROM channel_revenue").fetchone()
        orders = db.execute("SELECT COUNT(*), SUM(order_cents) FROM orders").fetchone()
        payments = db.execute("SELECT COUNT(*), COUNT(DISTINCT order_id) FROM payments").fetchone()
    return dict(tests=tests, affected=sorted(suspects), booked=revenue[0], paid=revenue[1],
                orders=orders[0], expected_booked=orders[1], events=payments[0],
                orders_with_payments=payments[1])


def build(project):
    env = dict(os.environ, DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    result = subprocess.run(
        ["dbt", "build", "--profiles-dir", ".", "--no-use-colors", "--quiet"],
        cwd=project, env=env, capture_output=True, text=True, timeout=180)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stdout + result.stderr)
    info = inspect_build(project)
    if bool(result.returncode) != any(info["tests"].values()):
        raise RuntimeError("Unexpected dbt status: " + result.stdout)
    return info


def messages(source, info):
    for name in SEEDS:
        source = source.replace("{{ ref('" + name + "') }}", name)
    return [
        {"role": "system", "content": "Fix a DuckDB query. Return only one complete SQL SELECT, no prose. "
         "Use a subquery if needed. No dbt syntax, CTE, ORDER BY or LIMIT."},
        {"role": "user", "content": f"""orders(order_id, channel, order_cents): one row per order.
payments(payment_id, order_id, amount_cents): zero or many signed events per order.
Report one row for every channel including orders without payments.
booked_cents must sum each order exactly once. paid_cents sums all signed payments.
Return columns channel, booked_cents, paid_cents. Do not discard equal amounts.
dbt diagnostics: {json.dumps(info, sort_keys=True)}
Broken SQL:
{source}
Correct the join grain and keep the original column names."""}
    ]


def as_model(sql):
    """Only accept a narrow two-source aggregation before creating dbt refs."""
    allowed = set("""select from table identifier column alias group join eq sum coalesce
                     literal tablealias subquery paren cast datatype""".split())
    statements = sqlglot.parse(sql, read="duckdb")
    if len(sql) > 1600 or len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise ValueError("Expected one SELECT")
    tree = statements[0]
    for node in tree.walk():
        if node.key not in allowed:
            raise ValueError(f"Unsupported SQL operation: {node.key}")
        node.comments = None
    tables = list(tree.find_all(exp.Table))
    if (len(tables) != 2 or {t.name.lower() for t in tables} != SEEDS
            or any(len(t.parts) != 1 for t in tables)):
        raise ValueError("Only the two unqualified seed tables are in scope")
    joins = list(tree.find_all(exp.Join))
    if len(joins) != 1 or not isinstance(joins[0].args.get("on"), exp.EQ):
        raise ValueError("Expected a single equijoin")
    rendered = tree.sql(dialect="duckdb", pretty=True)
    if any(ch in rendered for ch in "{};"):
        raise ValueError("Unexpected template or statement delimiter")
    for t in tables:
        t.set("this", exp.Identifier(this="{{ ref('" + t.name.lower() + "') }}", quoted=False))
    return tree.sql(dialect="duckdb", pretty=True) + "\n"


def holdout(project):
    # A new channel with zero payments, repeated amounts, a refund and three installments.
    (project / "seeds/orders.csv").write_text(
        "order_id,channel,order_cents\n81,app,3000\n82,app,3000\n83,kiosk,4100\n84,web,2500\n")
    (project / "seeds/payments.csv").write_text(
        "payment_id,order_id,amount_cents\n1,81,1000\n2,81,1000\n3,81,1000\n"
        "4,82,3000\n5,82,-500\n6,84,2500\n")


def supports_rollup(info):
    """Only try the checkout-specific playbook when evidence supports join fanout."""
    failures = {name for name, n in info["tests"].items() if n}
    return (failures == {"bookings_reconcile"}
            and info["events"] > info["orders_with_payments"]
            and info["booked"] > info["expected_booked"])


def retry_messages(result):
    counts = json.dumps(result["tests"], sort_keys=True)
    return [
        {"role": "system", "content": "Write one DuckDB SQL SELECT statement. Return SQL only."},
        {"role": "user", "content": f"""dbt test failures: {counts}
Write a single-table aggregation using only payments(payment_id, order_id, amount_cents).
Return order_id and the sum of amount_cents as amount_cents per order_id.
Keep negative values. No filters. No joins."""}
    ]


class RepairState(TypedDict, total=False):
    source: str
    before: dict
    attempts: list
    proposal: dict
    candidate: str
    after: dict
    holdout: dict
    report: dict


def repair_graph(project, propose, notify=None):
    """Compile the dbt repair policy. The caller supplies a disposable checkout."""
    from langgraph.graph import END, START, StateGraph

    path = project / MODEL
    graph = StateGraph(RepairState)

    def diagnose(state):
        return {"source": path.read_text(encoding="utf-8"), "before": build(project)}

    def predict(state):
        prompt = (retry_messages(state["after"]) if state["attempts"]
                  else messages(state["source"], state["before"]))
        return {"proposal": propose(prompt)}

    def validate(state):
        sql = state["proposal"]["sql"]
        if state["attempts"]:
            sql = state["source"].replace("{{ ref('orders') }}", "orders").replace(
                "{{ ref('payments') }}", f"({sql})")
        return {"candidate": as_model(sql)}

    def verify(state):
        path.write_text(state["candidate"], encoding="utf-8", newline="\n")
        after = build(project)
        attempt = dict(scope="payments" if state["attempts"] else "full_model",
                       proposal=state["proposal"], result=after)
        return {"after": after, "attempts": [*state["attempts"], attempt]}

    def route_result(state):
        if not state["after"]["affected"]:
            return "holdout_check"
        if len(state["attempts"]) == 1 and supports_rollup(state["before"]):
            return "guided_retry"
        raise RuntimeError(f"Repair failed initial checks: {state['after']}")

    def holdout_check(state):
        holdout(project)
        unseen = build(project)
        if unseen["affected"]:
            raise RuntimeError(f"Repair failed holdout: {unseen}")
        return {"holdout": unseen}

    def review(state):
        patch = "".join(difflib.unified_diff(
            state["source"].splitlines(True), state["candidate"].splitlines(True),
            "a/warehouse/" + MODEL.as_posix(), "b/warehouse/" + MODEL.as_posix()))
        return {"report": dict(status="review", before=state["before"], attempts=state["attempts"],
                               after=state["after"], holdout=state["holdout"], patch=patch)}

    def no_change(state):
        return {"report": {"status": "no_change", "before": state["before"]}}

    def observed(name, fn):
        def step(state):
            if notify:
                notify(name, "started", {})
            update = fn(state)
            if notify:
                # Export evidence only. A patch is released after the graph finishes.
                data = {k: v for k, v in update.items()
                        if k in {"before", "proposal", "candidate", "after", "holdout"}}
                notify(name, "finished", data)
            return update
        return step

    for node in (diagnose, predict, validate, verify, holdout_check, review, no_change):
        graph.add_node(node.__name__, observed(node.__name__, node))
    graph.add_node("guided_retry", observed("guided_retry", predict))
    graph.add_edge(START, "diagnose")
    graph.add_conditional_edges("diagnose", lambda s: "predict" if s["before"]["affected"] else "no_change",
                                ["predict", "no_change"])
    graph.add_edge("predict", "validate")
    graph.add_edge("guided_retry", "validate")
    graph.add_edge("validate", "verify")
    graph.add_conditional_edges("verify", route_result, ["holdout_check", "guided_retry"])
    graph.add_edge("holdout_check", "review")
    graph.add_edge("review", END)
    graph.add_edge("no_change", END)
    return graph.compile()


def investigate(project, propose, notify=None):
    workflow = repair_graph(project, propose, notify)
    trace = []
    for update in workflow.stream({"attempts": []}, stream_mode="updates"):
        for node, change in update.items():
            trace.append(node)
            if "report" in change:
                return {**change["report"], "trace": trace}
    raise RuntimeError("Repair workflow did not reach a decision")


def summary(report):
    rows = ["## Checkout repair", "",
            "| Stage | Booked (cents) | Expected | Paid (cents) | Failing tests |",
            "| --- | ---: | ---: | ---: | ---: |"]
    stages = [("Initial", report["before"])]
    for attempt in report.get("attempts", []):
        stages.append((attempt["scope"], attempt["result"]))
    if "holdout" in report:
        stages.append(("Holdout", report["holdout"]))
    for label, r in stages:
        failures = sum(n > 0 for n in r["tests"].values())
        rows.append(f"| {label} | {r['booked']} | {r['expected_booked']} | {r['paid']} | {failures} |")
    if report["status"] == "review":
        rows += ["", "Verified on both fixtures. Review the proposed patch before applying it."]
    else:
        rows += ["", "No failed tests. Skipped inference."]
    return "\n".join(rows) + "\n"


def execute(live, notify=None):
    """Run one isolated checkout without sharing output files with other clients."""
    if live:
        from faultline.evaluation.taxi_lab.run import load
        model = None
        def propose(prompt):
            nonlocal model
            if model is None:
                model = load()
            generate, meta = model
            answer = dict(**generate(prompt), **meta)
            return answer
    else:
        saved = iter(json.loads(RECORDING.read_text(encoding="utf-8"))["attempts"])
        def propose(prompt):
            return next(saved)["proposal"]

    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "checkout"
        shutil.copytree(PROJECT, project, ignore=shutil.ignore_patterns(
            "target", "logs", "*.duckdb*", ".user.yml", "dbt_packages"))
        return investigate(project, propose, notify)


def run(live):
    out = ROOT / "runs"
    out.mkdir(exist_ok=True)
    patch_file = out / "checkout.patch"
    patch_file.unlink(missing_ok=True)
    (out / "checkout.json").unlink(missing_ok=True)
    (out / "checkout.md").unlink(missing_ok=True)
    report = execute(live)
    (out / "checkout.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (out / "checkout.md").write_text(summary(report), encoding="utf-8")
    if report["status"] == "review":
        patch_file.write_text(report["patch"], encoding="utf-8", newline="\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Run local Qwen instead of replaying SQL")
    run(parser.parse_args().live)
