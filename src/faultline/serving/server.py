"""Single-process API for running bundled dbt incidents with OTel-compatible traces."""
import asyncio
import importlib.util
import inspect
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, Column, Float, MetaData, String, Table, create_engine, inspect as sa_inspect, select, text
from starlette.middleware.trustedhost import TrustedHostMiddleware

from faultline.serving import otel_exporter
from faultline.repair.incident import execute
from faultline.paths import REPO_ROOT as ROOT
from faultline.models import available_local_models, is_model_cached
from faultline.repair.scenarios import SCENARIOS, execute_scenario

schema = MetaData()
runs = Table(
    "faultline_runs", schema,
    Column("id", String(32), primary_key=True),
    Column("scenario", String(32), nullable=False, server_default="checkout"),
    Column("mode", String(12), nullable=False),
    Column("status", String(16), nullable=False),
    Column("started", Float, nullable=False),
    Column("ended", Float),
    Column("events", JSON, nullable=False),
    Column("report", JSON),
    Column("error", String(240)),
)

ScenarioId = Literal[
    "checkout",
    "checkout_fanout",
    "late_arrivals",
    "incremental_backfill",
    "refund_leakage",
    "scd2_current_flag",
    "soft_deletes",
    "ratio_of_sums",
    "latest_snapshot",
    "healthy_checkout",
    "broken_source",
]


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["replay", "live"]
    scenario: ScenarioId = "checkout"
    model: Literal["qwen-0.5b", "qwen-1.5b", "qwen-3b", "qwen-7b"] = "qwen-1.5b"


def scenario_catalog():
    entries = [{
        "id": "checkout",
        "title": "Checkout fanout (guided)",
        "category": "repair",
        "expected_status": "review",
        "summary": "Guided two-step checkout repair from warehouse/ using the fanout rollup playbook.",
    }]
    for sc in SCENARIOS:
        entries.append({
            "id": sc.id,
            "title": sc.title,
            "category": sc.category,
            "expected_status": sc.expected_status,
            "summary": sc.summary,
        })
    return entries


def capabilities():
    model = ROOT / ".cache/model"
    files = ("model.safetensors", "tokenizer.json", "tokenizer_config.json", "config.json")
    weights = all((model / name).is_file() for name in files)
    libraries = all(importlib.util.find_spec(m) for m in ("torch", "transformers"))
    return {"dbt": bool(shutil.which("dbt")), "weights": weights, "libraries": libraries}


def _default_runner(live, notify, scenario="checkout", model_key="qwen-1.5b"):
    if scenario == "checkout":
        return execute(live, notify)
    return execute_scenario(scenario, live=live, notify=notify, strategy="diagnosed", model_key=model_key)


def _summarize_runs(rows):
    verified = sum(1 for r in rows if r["status"] == "review")
    safe_controls = sum(1 for r in rows if r["status"] in {"no_change", "blocked"})
    failed = sum(1 for r in rows if r["status"] in {"failed", "interrupted"})
    durations = [round((r["ended"] - r["started"]) * 1000) for r in rows if r["ended"] is not None]
    tokens_in = 0
    tokens_out = 0
    for r in rows:
        rep = r.get("report") or {}
        if isinstance(rep.get("telemetry"), dict):
            tokens_in += int(rep["telemetry"].get("prompt_tokens", 0))
            tokens_out += int(rep["telemetry"].get("completion_tokens", 0))
        else:
            for a in rep.get("attempts") or []:
                prop = a.get("proposal") or {}
                tokens_in += int(prop.get("prompt_tokens", 0))
                tokens_out += int(prop.get("tokens", 0))
    return {
        "total_runs": len(rows),
        "verified": verified,
        "safe_controls": safe_controls,
        "failed": failed,
        "prompt_tokens": tokens_in,
        "completion_tokens": tokens_out,
        "avg_duration_ms": round(sum(durations) / len(durations)) if durations else 0,
    }


_CONTROL_SCENARIOS = frozenset({"healthy_checkout", "broken_source"})
_PROM_STATUSES = ("review", "no_change", "blocked", "failed", "running", "interrupted")


def _format_prometheus_metrics(rows):
    status_counts = {st: 0 for st in _PROM_STATUSES}
    tokens_in = 0
    tokens_out = 0
    false_edits = 0
    duration_sum = 0.0
    duration_count = 0

    for r in rows:
        st = str(r.get("status") or "unknown")
        status_counts[st] = status_counts.get(st, 0) + 1
        rep = r.get("report") or {}
        if isinstance(rep.get("telemetry"), dict):
            tokens_in += int(rep["telemetry"].get("prompt_tokens", 0) or 0)
            tokens_out += int(rep["telemetry"].get("completion_tokens", 0) or 0)
        else:
            for a in rep.get("attempts") or []:
                prop = a.get("proposal") or {}
                tokens_in += int(prop.get("prompt_tokens", 0) or 0)
                tokens_out += int(prop.get("tokens", 0) or 0)

        if rep.get("false_edit") or (
            r.get("scenario") in _CONTROL_SCENARIOS and (st == "review" or bool(rep.get("patch")))
        ):
            false_edits += 1

        if r.get("ended") is not None and r.get("started") is not None:
            duration_sum += max(0.0, float(r["ended"]) - float(r["started"]))
            duration_count += 1

    lines = [
        "# HELP faultline_runs_total Total Faultline runs grouped by status.",
        "# TYPE faultline_runs_total counter",
    ]
    for st in sorted(status_counts):
        safe_st = st.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'faultline_runs_total{{status="{safe_st}"}} {status_counts[st]}')
    lines.extend([
        "# HELP faultline_tokens_total Total LLM tokens consumed by direction.",
        "# TYPE faultline_tokens_total counter",
        f'faultline_tokens_total{{direction="in"}} {tokens_in}',
        f'faultline_tokens_total{{direction="out"}} {tokens_out}',
        "# HELP faultline_false_edits_total Total false edits attempted on negative control scenarios.",
        "# TYPE faultline_false_edits_total counter",
        f"faultline_false_edits_total {false_edits}",
        "# HELP faultline_run_duration_seconds_sum Total wall-clock seconds across completed Faultline runs.",
        "# TYPE faultline_run_duration_seconds_sum counter",
        f"faultline_run_duration_seconds_sum {duration_sum:.6f}",
        "# HELP faultline_run_duration_seconds_count Total completed Faultline runs with recorded duration.",
        "# TYPE faultline_run_duration_seconds_count counter",
        f"faultline_run_duration_seconds_count {duration_count}",
    ])
    return "\n".join(lines) + "\n"


def resolve_bind_config(environ=None) -> tuple[str, int]:
    env = os.environ if environ is None else environ
    host = env.get("FAULTLINE_HOST") or ("0.0.0.0" if env.get("PORT") else "127.0.0.1")
    port = int(env.get("FAULTLINE_PORT") or env.get("PORT") or "8731")
    if not 1 <= port <= 65535:
        raise ValueError("Port must be in the range 1..65535")
    return host, port


def _cloud_demo(env) -> bool:
    return bool(env.get("K_SERVICE")) or env.get("FAULTLINE_CLOUD_DEMO") == "1"


def resolve_database_url(url=None, environ=None) -> str:
    env = os.environ if environ is None else environ
    if url is not None:
        return url
    if env.get("FAULTLINE_DATABASE_URL"):
        return env["FAULTLINE_DATABASE_URL"]
    storage = Path(tempfile.gettempdir()) / "faultline" if _cloud_demo(env) else ROOT / "runs"
    storage.mkdir(exist_ok=True)
    return f"sqlite:///{(storage / 'history.sqlite3').as_posix()}"


def _exact_hosts(name):
    value = os.getenv(name, "")
    if "*" in value:
        raise ValueError(f"{name} must contain only exact hostnames")
    entries = [value] if name == "FAULTLINE_HTTPS_HOST" else value.split(",")
    return {host.strip() for host in entries if host.strip()}


def make_app(url=None, runner=None, probe=capabilities):
    https_hosts = _exact_hosts("FAULTLINE_HTTPS_HOST") | _exact_hosts("FAULTLINE_HTTPS_HOSTS")
    hosts = {"localhost", "127.0.0.1"} | https_hosts | _exact_hosts("FAULTLINE_TRUSTED_HOSTS")
    active_runner = _default_runner if runner is None else runner
    runner_arity = len(inspect.signature(active_runner).parameters) if callable(active_runner) else 2
    engine = create_engine(resolve_database_url(url), pool_pre_ping=True)
    lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="faultline")

    @asynccontextmanager
    async def lifespan(app):
        schema.create_all(engine)
        existing_cols = {c["name"] for c in sa_inspect(engine).get_columns("faultline_runs")}
        if "scenario" not in existing_cols:
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE faultline_runs ADD COLUMN scenario VARCHAR(32) NOT NULL DEFAULT 'checkout'"
                ))
        with engine.begin() as conn:
            conn.execute(runs.update().where(runs.c.status == "running").values(
                status="interrupted", ended=time.time(), error="The previous process stopped."))
        try:
            yield
        finally:
            pool.shutdown(wait=True)
            engine.dispose()

    app = FastAPI(title="Faultline", version="2", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(hosts), www_redirect=False)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        # Cloud Run terminates TLS before forwarding to the container.
        expected = str(request.base_url).rstrip("/")
        if request.url.hostname in https_hosts:
            expected = f"https://{request.url.hostname}"
        if origin and origin != expected:
            return Response(status_code=403)
        if request.method == "POST" and request.headers.get("x-faultline") != "local":
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def save(key, **data):
        with engine.begin() as conn:
            conn.execute(runs.update().where(runs.c.id == key).values(**data))

    def work(key, mode, scenario, model_key, started):
        events = []

        def notify(name, phase, data):
            events.append(dict(node=name, phase=phase, time=time.time(), data=data))
            save(key, events=events)

        try:
            if runner_arity >= 4:
                report = active_runner(mode == "live", notify, scenario, model_key)
            elif runner_arity == 3:
                report = active_runner(mode == "live", notify, scenario)
            else:
                report = active_runner(mode == "live", notify)
            status = report["status"]
            save(key, status=status, ended=time.time(), report=report)
        except Exception:
            logging.exception("Run %s (%s) failed", key, scenario)
            step = events[-1]["node"] if events else "startup"
            status, report = "failed", None
            save(key, status=status, ended=time.time(),
                 error=f"Stopped at {step}. Check the server log for details.")
        finally:
            lock.release()

        try:
            result = otel_exporter.export_run_telemetry(key, scenario, started, events, status, report)
            if result["error"]:
                logging.warning("OTLP export for run %s: %s", key, result["error"])
        except Exception:
            logging.exception("OTLP export failed for run %s", key)

    def find(key):
        with engine.connect() as conn:
            row = conn.execute(select(runs).where(runs.c.id == key)).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Run not found")
        return dict(row)

    @app.get("/healthz")
    def health():
        return {
            "status": "ok",
            "service": os.getenv("K_SERVICE") or "faultline-local",
            "mode": "cloud_demo" if _cloud_demo(os.environ) else "local",
            "dbt": bool(probe().get("dbt")),
        }

    @app.get("/", response_class=HTMLResponse)
    def home():
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        return page.replace('<html lang="en">', '<html lang="en" data-local="true">', 1)

    @app.get("/api/runs")
    def history():
        cols = runs.c
        query = select(cols.id, cols.scenario, cols.mode, cols.status, cols.started, cols.ended, cols.report)
        with engine.connect() as conn:
            rows = [dict(row) for row in conn.execute(query.order_by(cols.started.desc()).limit(50)).mappings()]
        summary = [
            {k: row[k] for k in ("id", "scenario", "mode", "status", "started", "ended")}
            for row in rows
        ]
        return {
            "runs": summary,
            "capabilities": probe(),
            "models": available_local_models(),
            "scenarios": scenario_catalog(),
            "telemetry": _summarize_runs(rows),
        }

    @app.post("/api/runs", status_code=202)
    def start(body: RunRequest):
        ready = probe()
        if not ready["dbt"]:
            raise HTTPException(503, "Activate the environment containing dbt.")
        model_ready = ready["weights"] if body.model == "qwen-1.5b" else is_model_cached(body.model)
        if body.mode == "live" and not (ready["libraries"] and model_ready):
            raise HTTPException(409, f"Install model dependencies and fetch {body.model} first.")
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Another run is active.")
        key = uuid4().hex
        started = time.time()
        try:
            with engine.begin() as conn:
                conn.execute(runs.insert().values(
                    id=key, scenario=body.scenario, mode=body.mode,
                    started=started, events=[], status="running",
                ))
            pool.submit(work, key, body.mode, body.scenario, body.model, started)
        except Exception:
            lock.release()
            raise
        return {"id": key, "scenario": body.scenario, "model": body.model}

    @app.get("/metrics")
    def prometheus_metrics():
        cols = runs.c
        query = select(cols.scenario, cols.status, cols.started, cols.ended, cols.report)
        with engine.connect() as conn:
            rows = [dict(row) for row in conn.execute(query).mappings()]
        return Response(
            _format_prometheus_metrics(rows),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/api/rca/demo")
    def rca_demo():
        demo_path = ROOT / "examples" / "rca-demo.json"
        if not demo_path.is_file():
            raise HTTPException(404, "Recorded RCA demo snapshot not found.")
        return json.loads(demo_path.read_text(encoding="utf-8"))

    @app.get("/api/runs/{key}")
    def detail(key: str):
        return find(key)

    @app.get("/api/runs/{key}/stream")
    def stream_run(key: str):
        find(key)

        async def event_generator():
            last_sig = None
            while True:
                row = find(key)
                sig = (row["status"], len(row.get("events") or []), row.get("ended"), row.get("error"))
                if sig != last_sig:
                    last_sig = sig
                    yield f"data: {json.dumps(row, separators=(',', ':'))}\n\n"
                if row["status"] != "running":
                    break
                await asyncio.sleep(0.05)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.get("/api/runs/{key}/trace")
    def otel_trace(key: str):
        row = find(key)
        return otel_exporter.build_otlp_trace_payload(
            row["id"], row["scenario"], row["started"], row["events"], row["status"],
        )

    @app.get("/api/runs/{key}/patch")
    def patch(key: str):
        row = find(key)
        if row["status"] != "review":
            raise HTTPException(409, "No verified patch")
        return Response(
            row["report"]["patch"], media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="{row["scenario"]}-{key[:8]}.patch"'},
        )

    return app


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({"severity": record.levelname, "message": super().format(record)})


if __name__ == "__main__":
    host, port = resolve_bind_config()
    log_config = uvicorn.config.LOGGING_CONFIG
    if os.getenv("K_SERVICE") or os.getenv("FAULTLINE_JSON_LOGS") == "1":
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonFormatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
        log_config = None  # Let Uvicorn use the same JSON handler as application logs.
    uvicorn.run(make_app(), host=host, port=port, proxy_headers=False, log_config=log_config)
