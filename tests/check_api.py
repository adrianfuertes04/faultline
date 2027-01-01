"""Exercise the API on a fresh SQLite file or a dedicated Postgres test database."""
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from faultline.serving.server import ROOT, make_app, resolve_bind_config, resolve_database_url

HEADERS = {"X-Faultline": "local"}
BASE = "http://127.0.0.1:8731"


def ready():
    return dict(dbt=True, weights=True, libraries=True)


def finish(client, key):
    for _ in range(150):
        row = client.get("/api/runs/" + key).json()
        if row["status"] != "running":
            return row
        time.sleep(.02)
    raise AssertionError("Worker did not finish")


class RuntimeConfigTests(unittest.TestCase):
    def test_bind_config(self):
        self.assertEqual(resolve_bind_config({}), ("127.0.0.1", 8731))
        self.assertEqual(resolve_bind_config({"PORT": "8080"}), ("0.0.0.0", 8080))
        self.assertEqual(resolve_bind_config({"FAULTLINE_PORT": "9000"}), ("127.0.0.1", 9000))
        env = {"PORT": "8080", "FAULTLINE_HOST": "localhost", "FAULTLINE_PORT": "8731"}
        self.assertEqual(resolve_bind_config(env), ("localhost", 8731))
        env.update(FAULTLINE_HOST="", FAULTLINE_PORT="")
        self.assertEqual(resolve_bind_config(env), ("0.0.0.0", 8080))
        for port in ("0", "-1", "65536", "8080.5", "invalid"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                resolve_bind_config({"FAULTLINE_PORT": port, "PORT": "8080"})

    def test_database_url(self):
        configured = "postgresql+psycopg://postgres/faultline"
        env = {"K_SERVICE": "faultline", "FAULTLINE_DATABASE_URL": configured}
        self.assertEqual(resolve_database_url("sqlite://", env), "sqlite://")
        self.assertEqual(resolve_database_url(environ=env), configured)
        local = ROOT / "runs" / "history.sqlite3"
        self.assertEqual(resolve_database_url(environ={}), f"sqlite:///{local.as_posix()}")
        with tempfile.TemporaryDirectory() as tmp, patch("tempfile.gettempdir", return_value=tmp):
            history = Path(tmp) / "faultline" / "history.sqlite3"
            for env in ({"K_SERVICE": "faultline"}, {"FAULTLINE_CLOUD_DEMO": "1"}):
                with self.subTest(env=env):
                    self.assertEqual(resolve_database_url(environ=env), f"sqlite:///{history.as_posix()}")
                    self.assertTrue(history.parent.is_dir())


class ApiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        default = "sqlite:///" + (Path(folder.name) / "test.sqlite3").as_posix()
        self.url = os.getenv("FAULTLINE_TEST_POSTGRES", default)

    def client(self, runner, probe=ready):
        return TestClient(make_app(self.url, runner, probe), base_url=BASE)

    def test_isolated_run_and_history(self):
        entered, release = Event(), Event()

        def run(live, notify):
            assert live
            notify("diagnose", "started", {})
            entered.set()
            assert release.wait(5)
            notify("diagnose", "finished", {"before": {"orders": 6, "tests": {"ok": 0}}})
            return {"status": "review", "patch": "verified diff"}

        with self.client(run) as web:
            self.assertIn("data-local", web.get("/").text)
            response = web.post("/api/runs", headers=HEADERS, json={"mode": "live"})
            self.assertEqual(response.status_code, 202)
            key = response.json()["id"]
            self.assertEqual(response.json()["scenario"], "checkout")
            self.assertTrue(entered.wait(4))
            url = "/api/runs/" + key
            try:
                self.assertEqual(web.get(url).json()["events"][0]["phase"], "started")
                self.assertEqual(web.get(url + "/patch").status_code, 409)
                self.assertEqual(web.post("/api/runs", headers=HEADERS,
                                          json={"mode": "replay"}).status_code, 409)
            finally:
                release.set()
            self.assertEqual(finish(web, key)["status"], "review")
            trace = web.get(url + "/trace").json()
            spans = trace["resourceSpans"][0]["scopeSpans"][0]["spans"]
            self.assertEqual(len(spans), 2)
            self.assertEqual(spans[0]["name"], "faultline.run.checkout")

        with self.client(run) as web:
            listing = web.get("/api/runs").json()
            self.assertEqual(listing["runs"][0]["id"], key)
            self.assertIn("checkout", {s["id"] for s in listing["scenarios"]})
            self.assertGreaterEqual(listing["telemetry"]["verified"], 1)
            self.assertEqual(web.get(url + "/patch").text, "verified diff")
            self.assertEqual(len(web.get(url).json()["events"]), 2)

    def test_multi_scenario_dispatch_and_telemetry(self):
        seen = []

        def run(live, notify, scenario):
            seen.append((live, scenario))
            notify("diagnose", "started", {})
            notify("diagnose", "finished", {"before": {"tests": {"settled": 0}}})
            if scenario == "broken_source":
                return {"status": "blocked", "telemetry": {"prompt_tokens": 0, "completion_tokens": 0}}
            return {
                "status": "review",
                "patch": f"diff for {scenario}",
                "telemetry": {"prompt_tokens": 535, "completion_tokens": 81},
            }

        with self.client(run) as web:
            r1 = web.post("/api/runs", headers=HEADERS,
                          json={"mode": "replay", "scenario": "late_arrivals"})
            self.assertEqual(r1.status_code, 202)
            k1 = r1.json()["id"]
            self.assertEqual(finish(web, k1)["status"], "review")
            self.assertEqual(web.get(f"/api/runs/{k1}/patch").text, "diff for late_arrivals")

            r2 = web.post("/api/runs", headers=HEADERS,
                          json={"mode": "replay", "scenario": "broken_source"})
            self.assertEqual(r2.status_code, 202)
            k2 = r2.json()["id"]
            self.assertEqual(finish(web, k2)["status"], "blocked")
            self.assertEqual(web.get(f"/api/runs/{k2}/patch").status_code, 409)

            listing = web.get("/api/runs").json()
            self.assertGreaterEqual(listing["telemetry"]["prompt_tokens"], 535)
            self.assertGreaterEqual(listing["telemetry"]["safe_controls"], 1)
        self.assertEqual(seen, [(False, "late_arrivals"), (False, "broken_source")])

    def test_model_catalog_and_scenario_dispatch(self):
        # The request schema currently accepts the three original checkpoints.
        models = ("qwen-0.5b", "qwen-1.5b", "qwen-3b")
        scenarios = ("scd2_current_flag", "soft_deletes", "ratio_of_sums", "latest_snapshot")

        def run(live, notify, scenario, model_key):
            return {"status": "review", "live": live, "scenario": scenario, "model": model_key}

        with self.client(run) as web:
            listing = web.get("/api/runs").json()
            self.assertIsInstance(listing["models"], list)
            self.assertCountEqual([m["id"] for m in listing["models"]], (*models, "qwen-7b"))
            for entry in listing["models"]:
                self.assertIsInstance(entry["cached"], bool)
                self.assertGreater(entry["params_b"], 0)
                self.assertTrue(entry["label"])
            self.assertTrue(set(scenarios).issubset({s["id"] for s in listing["scenarios"]}))
            for scenario in scenarios:
                for model in models:
                    with self.subTest(scenario=scenario, model=model):
                        data = {"mode": "replay", "scenario": scenario, "model": model}
                        response = web.post("/api/runs", headers=HEADERS, json=data)
                        self.assertEqual(response.status_code, 202)
                        started = response.json()
                        self.assertEqual(started["scenario"], scenario)
                        self.assertEqual(started["model"], model)
                        row = finish(web, started["id"])
                        self.assertEqual(row["report"], {
                            "status": "review", "live": False, "scenario": scenario, "model": model,
                        })

    def test_cloud_run_host_and_https_origin(self):
        host = "faultline-123.europe-west1.run.app"
        with patch.dict(os.environ, FAULTLINE_HTTPS_HOST=host), self.client(None) as web:
            for origin, status in [(f"https://{host}", 200), (f"http://{host}", 403),
                                   ("https://other.run.app", 403)]:
                response = web.get("/api/runs", headers={"host": host, "origin": origin})
                self.assertEqual(response.status_code, status)
            self.assertEqual(web.get("/api/runs", headers={"host": "other.run.app"}).status_code, 400)

    def test_multiple_https_hosts(self):
        primary = "faultline-123.europe-west1.run.app"
        custom = "faultline-lab.cloud.run"
        legacy = "legacy.run.app"
        with patch.dict(os.environ, FAULTLINE_HTTPS_HOST=legacy,
                        FAULTLINE_HTTPS_HOSTS=f"{primary}, {custom}, "), self.client(None) as web:
            for host in (primary, custom, legacy):
                other = custom if host == primary else primary
                for origin, status in [(f"https://{host}", 200), (f"http://{host}", 403),
                                       (f"https://{other}", 403), ("https://other.run.app", 403)]:
                    with self.subTest(host=host, origin=origin):
                        response = web.get("/healthz", headers={"host": host, "origin": origin})
                        self.assertEqual(response.status_code, status)
            self.assertEqual(web.get("/healthz", headers={"host": "other.run.app"}).status_code, 400)
        for name in ("FAULTLINE_HTTPS_HOST", "FAULTLINE_HTTPS_HOSTS"):
            for invalid in ("*", "*.run.app", "a*pi", f"{primary},*.cloud.run"):
                with self.subTest(name=name, invalid=invalid), patch.dict(os.environ, {name: invalid}):
                    with self.assertRaisesRegex(ValueError, name):
                        make_app(self.url)

    def test_healthz_without_database_access(self):
        with self.client(None, lambda: {"dbt": False}) as web, patch("sqlalchemy.engine.Engine.connect") as connect:
            for service, demo, mode in [("", "", "local"), ("faultline", "", "cloud_demo"),
                                        ("", "1", "cloud_demo")]:
                with self.subTest(service=service, demo=demo), patch.dict(
                    os.environ, K_SERVICE=service, FAULTLINE_CLOUD_DEMO=demo
                ):
                    response = web.get("/healthz")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {
                        "status": "ok", "service": service or "faultline-local", "mode": mode, "dbt": False,
                    })
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                    self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            connect.assert_not_called()

    def test_trusted_metrics_hosts(self):
        with patch.dict(os.environ, FAULTLINE_TRUSTED_HOSTS="api"), self.client(None) as web:
            self.assertEqual(web.get("/metrics", headers={"host": "api:8731"}).status_code, 200)
            self.assertEqual(web.get("/metrics", headers={"host": "other:8731"}).status_code, 400)
            self.assertEqual(web.get("/metrics").status_code, 200)
        with patch.dict(os.environ, FAULTLINE_TRUSTED_HOSTS="api, proxy "), self.client(None) as web:
            self.assertEqual(web.get("/metrics", headers={"host": "proxy:8731"}).status_code, 200)
        for invalid in ("*", "api,*.example.com", "a*pi"):
            with self.subTest(invalid=invalid), patch.dict(os.environ, FAULTLINE_TRUSTED_HOSTS=invalid):
                with self.assertRaisesRegex(ValueError, "FAULTLINE_TRUSTED_HOSTS"):
                    make_app(self.url)

    def test_refuse_unknown_requests(self):
        with self.client(None, lambda: {**ready(), "weights": False}) as web:
            self.assertEqual(web.get("/api/runs/missing").status_code, 404)
            self.assertEqual(web.get("/api/runs/missing/trace").status_code, 404)
            self.assertEqual(web.get("/api/runs/missing/stream").status_code, 404)
            self.assertEqual(web.get("/api/runs", headers={"host": "other.invalid"}).status_code, 400)
            self.assertEqual(web.post("/api/runs", json={"mode": "replay"}).status_code, 403)
            self.assertEqual(web.post("/api/runs", json={"mode": "replay"},
                                      headers={**HEADERS, "origin": "https://other.invalid"}).status_code, 403)
            for data in [{"mode": "bad"}, {"mode": "replay", "sql": "SELECT 1"},
                         {"mode": "replay", "model": "unknown_model"},
                         {"mode": "replay", "scenario": "unknown_scenario"}]:
                self.assertEqual(web.post("/api/runs", headers=HEADERS, json=data).status_code, 422)
            self.assertEqual(web.post("/api/runs", headers=HEADERS,
                                      json={"mode": "live"}).status_code, 409)

    def test_failure_does_not_leak_or_publish_and_releases_worker(self):
        def run(live, notify):
            if live:
                raise RuntimeError("internal detail")
            return {"status": "no_change", "before": {}}

        with self.client(run) as web, self.assertLogs(level="ERROR"):
            for mode, status in [("live", "failed"), ("replay", "no_change")]:
                key = web.post("/api/runs", headers=HEADERS, json={"mode": mode}).json()["id"]
                row = finish(web, key)
                self.assertEqual(row["status"], status)
                self.assertNotIn("internal detail", str(row))
                self.assertEqual(web.get("/api/runs/" + key + "/patch").status_code, 409)


    def test_prometheus_metrics_sse_stream_and_rca_demo(self):
        step_ready = Event()

        def run(live, notify, scenario):
            notify("diagnose", "started", {})
            step_ready.wait(0.2)
            notify("diagnose", "finished", {"before": {"tests": {"settled": 0}}})
            return {
                "status": "review",
                "patch": f"diff for {scenario}",
                "telemetry": {"prompt_tokens": 320, "completion_tokens": 64},
            }

        with self.client(run) as web:
            def parse_metric(text, name):
                for line in text.splitlines():
                    if line.startswith(name + " "):
                        return float(line.split()[-1])
                return 0.0

            before_text = web.get("/metrics").text
            before_review = parse_metric(before_text, 'faultline_runs_total{status="review"}')
            before_in = parse_metric(before_text, 'faultline_tokens_total{direction="in"}')
            before_out = parse_metric(before_text, 'faultline_tokens_total{direction="out"}')
            before_count = parse_metric(before_text, "faultline_run_duration_seconds_count")

            resp = web.post("/api/runs", headers=HEADERS,
                            json={"mode": "replay", "scenario": "checkout_fanout"})
            self.assertEqual(resp.status_code, 202)
            key = resp.json()["id"]

            events = []
            with web.stream("GET", f"/api/runs/{key}/stream") as stream:
                self.assertEqual(stream.status_code, 200)
                self.assertIn("text/event-stream", stream.headers.get("content-type", ""))
                for line in stream.iter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[len("data: "):]))
                        step_ready.set()

            self.assertGreaterEqual(len(events), 1)
            self.assertEqual(events[-1]["status"], "review")
            self.assertEqual(events[-1]["id"], key)

            metrics_resp = web.get("/metrics")
            self.assertEqual(metrics_resp.status_code, 200)
            self.assertIn("text/plain", metrics_resp.headers.get("content-type", ""))
            body = metrics_resp.text
            self.assertEqual(parse_metric(body, 'faultline_runs_total{status="review"}'), before_review + 1)
            self.assertEqual(parse_metric(body, 'faultline_tokens_total{direction="in"}'), before_in + 320)
            self.assertEqual(parse_metric(body, 'faultline_tokens_total{direction="out"}'), before_out + 64)
            self.assertIn("faultline_false_edits_total 0", body)
            self.assertIn("faultline_run_duration_seconds_sum ", body)
            self.assertEqual(parse_metric(body, "faultline_run_duration_seconds_count"), before_count + 1)

            demo_resp = web.get("/api/rca/demo")
            self.assertEqual(demo_resp.status_code, 200)
            demo = demo_resp.json()
            self.assertEqual(demo["total"], 5)
            self.assertEqual(demo["correct"], 5)
            self.assertEqual(demo["accuracy"], 1.0)
            self.assertEqual(len(demo["cases"]), 5)
            for case in demo["cases"]:
                self.assertIn("dag_graph", case)
                self.assertIn("invariants", case)
                self.assertIn("pr_preview", case)
                self.assertIn("```mermaid", case["pr_preview"])


if __name__ == "__main__":
    unittest.main()
