"""Package the two recorded runs in a self-contained, offline trace explorer."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    runs = [json.loads((ROOT / "reports" / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("retry", "profile")]
    source = (ROOT / "viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(runs, separators=(",", ":")).replace("<", "\\u003c")
    checkout = json.loads((ROOT / "examples/checkout.json").read_text(encoding="utf-8"))
    checkout["source"] = (ROOT / "warehouse/models/channel_revenue.sql").read_text(encoding="utf-8")
    incident = json.dumps(checkout, separators=(",", ":")).replace("<", "\\u003c")
    (ROOT / "index.html").write_text(source.replace("/*RUNS*/", payload).replace("/*CHECKOUT*/", incident),
                                    encoding="utf-8", newline="\n")
