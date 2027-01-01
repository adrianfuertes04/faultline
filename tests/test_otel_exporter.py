"""Exercise OTLP serialization and the real HTTP transport without a running stack."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.util import find_spec
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from faultline.serving import otel_exporter

HAS_API = all(find_spec(name) for name in ("fastapi", "httpx", "sqlalchemy", "uvicorn"))
START = 1_760_000_000.0
EVENTS = [
    {"node": "diagnose", "phase": "started", "time": START, "data": {}},
    {"node": "diagnose", "phase": "finished", "time": START + .1,
     "data": {"before": {"tests": {"orders": 0}}}},
    {"node": "tool.query", "phase": "started", "time": START + .1, "data": {}},
    {"node": "tool.query", "phase": "finished", "time": START + .2, "data": {}},
    {"node": "predict", "phase": "started", "time": START + .2, "data": {}},
    {"node": "predict", "phase": "finished", "time": START + .5,
     "data": {"proposal": {"prompt_tokens": 210, "tokens": 31, "ms": 300}}},
]
ARGS = ("example", "late_arrivals", START, EVENTS, "review")


class Collector(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posts.append((self.path, self.headers["Content-Type"], body))
        code, reply = self.server.replies.get(self.path, (200, {}))
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, *args):
        pass


class ExporterTests(unittest.TestCase):
    def collector(self):
        server = HTTPServer(("127.0.0.1", 0), Collector)
        server.posts, server.replies = [], {}
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.endpoint = f"http://127.0.0.1:{server.server_port}"
        return server

    def test_posts_otlp_json(self):
        server = self.collector()
        with patch.dict(os.environ, OTEL_SERVICE_NAME="test-service"):
            result = otel_exporter.export_run_telemetry(*ARGS, endpoint=self.endpoint + "/")
        self.assertTrue(result["enabled"])
        self.assertIsNone(result["error"])
        self.assertTrue(result["traces_ok"] and result["metrics_ok"])
        self.assertEqual([(url, content) for url, content, _ in server.posts],
                         [("/v1/traces", "application/json"), ("/v1/metrics", "application/json")])
        trace = server.posts[0][2]["resourceSpans"][0]
        metrics = server.posts[1][2]["resourceMetrics"][0]
        for resource in (trace, metrics):
            self.assertIn({"key": "service.name", "value": {"stringValue": "test-service"}},
                          resource["resource"]["attributes"])

        spans = [s for scope in trace["scopeSpans"] for s in scope["spans"]]
        self.assertEqual(result["span_count"], 5)
        self.assertEqual(len({s["spanId"] for s in spans}), 5)
        self.assertRegex(result["trace_id"], r"^[0-9a-f]{32}$")
        run, diagnose, tool, predict, http = spans
        self.assertEqual(http["name"], "POST /api/runs")
        self.assertEqual(http["kind"], 2)
        self.assertNotIn("parentSpanId", http)
        self.assertEqual(run["name"], "faultline.run.late_arrivals")
        self.assertEqual(run["parentSpanId"], http["spanId"])
        self.assertEqual([diagnose["name"], tool["name"], predict["name"]],
                         ["faultline.diagnose", "faultline.tool.query", "faultline.predict"])
        for step in (diagnose, tool, predict):
            self.assertEqual(step["parentSpanId"], run["spanId"])
        ints = []
        for span in spans:
            self.assertRegex(span["spanId"], r"^[0-9a-f]{16}$")
            self.assertEqual(span["traceId"], result["trace_id"])
            for attr in span["attributes"]:
                if "intValue" in attr["value"]:
                    value = attr["value"]["intValue"]
                    self.assertRegex(value, r"^\d+$")
                    ints.append(value)
        self.assertIn("210", ints)
        values = {}
        for metric in metrics["scopeMetrics"][0]["metrics"]:
            data = metric.get("sum") or metric["gauge"]
            values[metric["name"]] = data["dataPoints"][0]["asInt"]
        self.assertEqual(values, {"faultline.otlp.runs": "1", "faultline.otlp.tokens.in": "210",
                                  "faultline.otlp.tokens.out": "31", "faultline.otlp.duration_ms": "500"})

    def test_disabled(self):
        with patch.dict(os.environ), patch("faultline.serving.otel_exporter.requests.post") as post:
            os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            result = otel_exporter.export_run_telemetry(*ARGS)
            self.assertFalse(result["enabled"])
            self.assertIsNone(result["error"])
            post.assert_not_called()

    def test_unreachable(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))  # Reserve a port without listening.
            endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}"
            result = otel_exporter.export_run_telemetry(*ARGS, endpoint=endpoint, timeout=.1)
        self.assertTrue(result["enabled"])
        self.assertFalse(result["traces_ok"] or result["metrics_ok"])
        self.assertTrue(result["error"])

    def test_independent_signal_errors(self):
        server = self.collector()
        server.replies["/v1/traces"] = (503, {})
        result = otel_exporter.export_run_telemetry(*ARGS, endpoint=self.endpoint)
        self.assertFalse(result["traces_ok"])
        self.assertTrue(result["metrics_ok"])
        self.assertIn("503", result["error"])
        server.replies = {"/v1/metrics": (200, {"partialSuccess": {"rejectedDataPoints": "1"}})}
        result = otel_exporter.export_run_telemetry(*ARGS, endpoint=self.endpoint)
        self.assertTrue(result["traces_ok"])
        self.assertFalse(result["metrics_ok"])

    @unittest.skipUnless(HAS_API, "install requirements/api.txt")
    def test_api_exports_terminal_runs(self):
        from fastapi.testclient import TestClient
        from check_api import BASE, HEADERS, finish, ready
        from faultline.serving.server import make_app

        server = self.collector()
        cases = {"late_arrivals": "review", "healthy_checkout": "no_change",
                 "broken_source": "blocked", "checkout": "failed"}

        def replay(live, notify, scenario):
            self.assertFalse(live)
            notify("diagnose", "started", {})
            notify("diagnose", "finished", {})
            if scenario == "checkout":
                raise RuntimeError("simulated failure")
            return {"status": cases[scenario], "telemetry": {"prompt_tokens": 24, "completion_tokens": 6}}

        traces = []
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, OTEL_EXPORTER_OTLP_ENDPOINT=self.endpoint):
            url = "sqlite:///" + (Path(tmp) / "runs.db").as_posix()
            with self.assertLogs(level="ERROR"), TestClient(make_app(url, replay, ready), base_url=BASE) as web:
                for scenario, expected in cases.items():
                    response = web.post("/api/runs", headers=HEADERS, json={"mode": "replay", "scenario": scenario})
                    self.assertEqual(response.status_code, 202)
                    key = response.json()["id"]
                    self.assertEqual(finish(web, key)["status"], expected)
                    traces.append(web.get(f"/api/runs/{key}/trace").json())

        # Lifespan shutdown joins the worker, including its final export.
        self.assertEqual(len(server.posts), 2 * len(cases))
        for index, trace in enumerate(traces):
            trace_post, metrics_post = server.posts[2 * index:2 * index + 2]
            self.assertEqual(trace_post, ("/v1/traces", "application/json", trace))
            self.assertEqual(metrics_post[0], "/v1/metrics")
            metrics = metrics_post[2]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
            values = {m["name"]: m["sum"]["dataPoints"][0]["asInt"] for m in metrics if "sum" in m}
            failed = list(cases.values())[index] == "failed"
            self.assertEqual(values["faultline.otlp.tokens.in"], "0" if failed else "24")
            self.assertEqual(values["faultline.otlp.tokens.out"], "0" if failed else "6")

    @unittest.skipUnless(HAS_API, "install requirements/api.txt")
    def test_exporter_exception_cannot_fail_a_run(self):
        from fastapi.testclient import TestClient
        from check_api import BASE, HEADERS, finish, ready
        from faultline.serving.server import make_app

        def replay(live, notify):
            return {"status": "no_change"}

        with tempfile.TemporaryDirectory() as tmp, self.assertLogs(level="ERROR") as logs:
            url = "sqlite:///" + (Path(tmp) / "runs.db").as_posix()
            with patch.object(otel_exporter, "export_run_telemetry", side_effect=RuntimeError("test")):
                with TestClient(make_app(url, replay, ready), base_url=BASE) as web:
                    for _ in range(2):
                        response = web.post("/api/runs", headers=HEADERS, json={"mode": "replay"})
                        self.assertEqual(response.status_code, 202)
                        self.assertEqual(finish(web, response.json()["id"])["status"], "no_change")
            self.assertEqual(sum("OTLP export failed" in line for line in logs.output), 2)


if __name__ == "__main__":
    unittest.main()
