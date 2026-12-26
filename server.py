"""Local, single-process API for running the bundled checkout incident."""
import importlib.util
import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Literal
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, Column, Float, MetaData, String, Table, create_engine, select
from starlette.middleware.trustedhost import TrustedHostMiddleware

from incident import ROOT, execute

schema = MetaData()
runs = Table(
    "faultline_runs", schema,
    Column("id", String(32), primary_key=True),
    Column("mode", String(12), nullable=False),
    Column("status", String(16), nullable=False),
    Column("started", Float, nullable=False),
    Column("ended", Float),
    Column("events", JSON, nullable=False),
    Column("report", JSON),
    Column("error", String(240)),
)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["replay", "live"]


def capabilities():
    model = ROOT / ".cache/model"
    files = ("model.safetensors", "tokenizer.json", "tokenizer_config.json", "config.json")
    weights = all((model / name).is_file() for name in files)
    libraries = all(importlib.util.find_spec(m) for m in ("torch", "transformers"))
    return {"dbt": bool(shutil.which("dbt")), "weights": weights, "libraries": libraries}


def make_app(url=None, runner=execute, probe=capabilities):
    storage = ROOT / "runs"
    storage.mkdir(exist_ok=True)
    engine = create_engine(url or os.environ.get("FAULTLINE_DATABASE_URL")
                           or f"sqlite:///{(storage / 'history.sqlite3').as_posix()}",
                           pool_pre_ping=True)
    lock = threading.Lock()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="checkout")

    @asynccontextmanager
    async def lifespan(app):
        schema.create_all(engine)
        with engine.begin() as conn:
            conn.execute(runs.update().where(runs.c.status == "running").values(
                status="interrupted", ended=time.time(), error="The previous process stopped."))
        try:
            yield
        finally:
            pool.shutdown(wait=True)
            engine.dispose()

    app = FastAPI(title="Faultline", version="1", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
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

    def work(key, mode):
        events = []

        def notify(name, phase, data):
            events.append(dict(node=name, phase=phase, time=time.time(), data=data))
            save(key, events=events)

        try:
            report = runner(mode == "live", notify)
            save(key, status=report["status"], ended=time.time(), report=report)
        except Exception:
            logging.exception("Checkout run %s failed", key)
            step = events[-1]["node"] if events else "startup"
            save(key, status="failed", ended=time.time(),
                 error=f"Stopped at {step}. Check the server log for details.")
        finally:
            lock.release()

    def find(key):
        with engine.connect() as conn:
            row = conn.execute(select(runs).where(runs.c.id == key)).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Run not found")
        return dict(row)

    @app.get("/", response_class=HTMLResponse)
    def home():
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        return page.replace('<html lang="en">', '<html lang="en" data-local="true">', 1)

    @app.get("/api/runs")
    def history():
        cols = runs.c
        query = select(cols.id, cols.mode, cols.status, cols.started, cols.ended)
        with engine.connect() as conn:
            entries = conn.execute(query.order_by(cols.started.desc()).limit(50)).mappings()
            return {"runs": [dict(row) for row in entries], "capabilities": probe()}

    @app.post("/api/runs", status_code=202)
    def start(body: RunRequest):
        ready = probe()
        if not ready["dbt"]:
            raise HTTPException(503, "Activate the environment containing dbt.")
        if body.mode == "live" and not (ready["libraries"] and ready["weights"]):
            raise HTTPException(409, "Install the model dependencies and fetch the model first.")
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Another run is active.")
        key = uuid4().hex
        try:
            with engine.begin() as conn:
                conn.execute(runs.insert().values(id=key, mode=body.mode, started=time.time(),
                                                  events=[], status="running"))
            pool.submit(work, key, body.mode)
        except Exception:
            lock.release()
            raise
        return {"id": key}

    @app.get("/api/runs/{key}")
    def detail(key: str):
        return find(key)

    @app.get("/api/runs/{key}/patch")
    def patch(key: str):
        row = find(key)
        if row["status"] != "review":
            raise HTTPException(409, "No verified patch")
        return Response(row["report"]["patch"], media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="checkout-{key[:8]}.patch"'})

    return app


if __name__ == "__main__":
    uvicorn.run(make_app(), host="127.0.0.1", port=8731, proxy_headers=False)
