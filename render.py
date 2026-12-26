"""Package the two recorded runs in a self-contained, offline trace explorer."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if __name__ == "__main__":
    runs = [json.loads((ROOT / "reports" / f"{name}.json").read_text(encoding="utf-8"))
            for name in ("retry", "profile")]
    source = (ROOT / "viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(runs, separators=(",", ":")).replace("<", "\\u003c")
    (ROOT / "index.html").write_text(source.replace("/*RUNS*/", payload),
                                    encoding="utf-8", newline="\n")
