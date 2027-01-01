"""Package the two recorded runs in a self-contained, offline trace explorer."""
import base64
import json
from pathlib import Path
import sqlglot

WEB = Path(__file__).resolve().parent
ROOT = WEB.parent
if __name__ == "__main__":
    runs = [json.loads((ROOT / "reports" / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("retry", "profile")]
    source = (WEB / "viewer.html").read_text(encoding="utf-8")
    for key, path in [("CSS", "ui/styles.css"), ("JS", "ui/viewer.js"),
                      ("RUNNER", "ui/runner.js"), ("SUITE", "ui/suite.js"),
                      ("RCA", "ui/rca.js"), ("SKYLINE", "ui/skyline.js")]:
        source = source.replace(f"/*{key}*/", (WEB / path).read_text(encoding="utf-8"))
    sample = json.loads((ROOT / "examples/live-trace.json").read_text(encoding="utf-8"))
    source = source.replace("/*SAMPLE*/", json.dumps(sample, separators=(",", ":")).replace("<", "\\u003c"))
    suites = [json.loads((ROOT / "examples" / name).read_text(encoding="utf-8"))
              for name in ("suite-baseline.json", "suite.json")]
    source = source.replace("/*SUITES*/", json.dumps(suites, separators=(",", ":")).replace("<", "\\u003c"))
    scaling_path = ROOT / "examples/scaling.json"
    if scaling_path.is_file():
        scaling = json.loads(scaling_path.read_text(encoding="utf-8"))
    else:
        prompt_ver = (suites[0].get("scorecard") or {}).get("prompt_version", "v1")
        scaling = {"prompt_version": prompt_ver, "runs": suites}
    source = source.replace("/*SCALING*/", json.dumps(scaling, separators=(",", ":")).replace("<", "\\u003c"))
    rca_demo_path = ROOT / "examples/rca-demo.json"
    rca_demo = json.loads(rca_demo_path.read_text(encoding="utf-8")) if rca_demo_path.is_file() else {"total": 0, "correct": 0, "accuracy": 0.0, "cases": []}
    source = source.replace("/*RCA_DEMO*/", json.dumps(rca_demo, separators=(",", ":")).replace("<", "\\u003c"))
    rlvr_v2_path = ROOT / "examples/rlvr-v2-summary.json"
    rlvr_v2 = json.loads(rlvr_v2_path.read_text(encoding="utf-8")) if rlvr_v2_path.is_file() else {}
    source = source.replace("/*RLVR_V2*/", json.dumps(rlvr_v2, separators=(",", ":")).replace("<", "\\u003c"))
    for placeholder, rel_path in [
        ("/*ABLATION*/", "examples/react-ablation.json"),
        ("/*NYC_DRIFT*/", "examples/nyc-drift-benchmark.json"),
        ("/*SECURITY*/", "examples/security-scorecard.json"),
        ("/*ENTERPRISE_REPAIR*/", "examples/enterprise-repair-benchmark.json"),
        ("/*DRIFT_MONITOR*/", "examples/drift-monitor-run.json"),
        ("/*FUZZER*/", "examples/holdout-fuzzer-report.json"),
        ("/*BLAST_RADIUS*/", "examples/blast-radius-report.json"),
        ("/*CONTRACTS*/", "examples/contract-synthesis-report.json"),
        ("/*COMPOUND*/", "examples/compound-repair-report.json"),
    ]:
        data_path = ROOT / rel_path
        data_obj = json.loads(data_path.read_text(encoding="utf-8")) if data_path.is_file() else {}
        source = source.replace(placeholder, json.dumps(data_obj, separators=(",", ":")).replace("<", "\\u003c"))
    for font in ["geist", "geist-mono"]:
        data = (WEB / "fonts" / f"{font}.woff2").read_bytes()
        license_text = (WEB / "fonts" / f"{font}-OFL.txt").read_text(encoding="utf-8")
        source = source.replace(f"__{font}__", base64.b64encode(data).decode())
        source = source.replace(f"/*{font}-license*/", f"/*{license_text}*/")
    payload = json.dumps(runs, separators=(",", ":")).replace("<", "\\u003c")
    checkout = json.loads((ROOT / "examples/checkout.json").read_text(encoding="utf-8"))
    checkout["source"] = (ROOT / "warehouse/models/channel_revenue.sql").read_text(encoding="utf-8")
    # Normalize casing and layout in the diff only. Copy and download use the original SQL.
    def display_sql(query):
        for table in ("orders", "payments"):
            query = query.replace("{{ ref('" + table + "') }}", table)
        return sqlglot.parse_one(query, read="duckdb").sql(dialect="duckdb", pretty=True)

    fixed = "\n".join(line[1:] for line in checkout["patch"].splitlines()
                      if line.startswith("+") and not line.startswith("+++"))
    checkout["display"] = [display_sql(sql) for sql in (
        checkout["source"], checkout["attempts"][0]["proposal"]["sql"], fixed, fixed)]
    incident = json.dumps(checkout, separators=(",", ":")).replace("<", "\\u003c")
    (ROOT / "index.html").write_text(source.replace("/*RUNS*/", payload).replace("/*CHECKOUT*/", incident),
                                    encoding="utf-8", newline="\n")
