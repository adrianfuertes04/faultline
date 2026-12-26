"""Exercise the API on a fresh SQLite file or a dedicated Postgres test database."""
import os
from pathlib import Path
import tempfile
from threading import Event
import time
import unittest

from fastapi.testclient import TestClient

from server import make_app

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
            notify("diagnose", "finished", {"before": {"orders": 6}})
            return {"status": "review", "patch": "verified diff"}

        with self.client(run) as web:
            self.assertIn("data-local", web.get("/").text)
            response = web.post("/api/runs", headers=HEADERS, json={"mode": "live"})
            self.assertEqual(response.status_code, 202)
            key = response.json()["id"]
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

        with self.client(run) as web:
            self.assertEqual(web.get("/api/runs").json()["runs"][0]["id"], key)
            self.assertEqual(web.get(url + "/patch").text, "verified diff")
            self.assertEqual(len(web.get(url).json()["events"]), 2)

    def test_refuse_unknown_requests(self):
        with self.client(None, lambda: {**ready(), "weights": False}) as web:
            self.assertEqual(web.get("/api/runs/missing").status_code, 404)
            self.assertEqual(web.get("/api/runs", headers={"host": "other.invalid"}).status_code, 400)
            self.assertEqual(web.post("/api/runs", json={"mode": "replay"}).status_code, 403)
            self.assertEqual(web.post("/api/runs", json={"mode": "replay"},
                                      headers={**HEADERS, "origin": "https://other.invalid"}).status_code, 403)
            for data in [{"mode": "bad"}, {"mode": "replay", "sql": "SELECT 1"}]:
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


if __name__ == "__main__":
    unittest.main()
