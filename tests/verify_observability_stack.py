"""Verify a running Faultline Compose stack with two replay runs. Requires only requests."""
import argparse
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlencode

import requests


def poll(label, check, deadline):
    """Retry reads only. A replay submission must never be duplicated on a timeout."""
    reason = "not ready"
    while time.monotonic() < deadline:
        try:
            result = check()
            if result:
                return result
        except requests.RequestException as exc:
            reason = str(exc)
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"{label} timed out ({reason})")


def trace_spans(trace):
    # Tempo uses batches for its v1 API. Newer responses may use resourceSpans.
    for batch in trace.get("batches") or trace.get("resourceSpans", []):
        for scope in batch.get("scopeSpans") or batch.get("instrumentationLibrarySpans", []):
            yield from scope.get("spans", [])


def prometheus_metrics(get, url):
    def samples(name):
        response = get(url + "/api/v1/query", params={"query": name}).json()
        if response["status"] != "success":
            raise RuntimeError(f"Prometheus query failed for {name}")
        return [s for s in response["data"]["result"] if s["metric"].get("instance") == "api:8731"]

    runs = samples("faultline_runs_total")
    total = sum(float(s["value"][1]) for s in runs)
    completed = {s["metric"].get("status") for s in runs if float(s["value"][1]) > 0}
    if total < 2 or not {"review", "blocked"} <= completed:
        return None
    edits = samples("faultline_false_edits_total")
    if not edits:
        return None
    if any(float(s["value"][1]) != 0 for s in edits):
        raise RuntimeError("Prometheus reported a nonzero faultline_false_edits_total")
    return {"instance": "api:8731", "faultline_runs_total": total, "faultline_false_edits_total": 0}


def tempo_trace(get, url, scenario, trace_id):
    trace = get(f"{url}/api/traces/{trace_id}", headers={"Accept": "application/json"}).json()
    names = {span["name"] for span in trace_spans(trace)}
    if not {"POST /api/runs", f"faultline.run.{scenario}", "faultline.diagnose"} <= names:
        return None
    search = get(url + "/api/search", params={"limit": 100}).json()
    if any(hit.get("traceID", hit.get("traceId", "")).lower().zfill(32) == trace_id
           for hit in search.get("traces", [])):
        return {"trace_id": trace_id, "spans": sorted(names), "search": True}


def screenshots(directory, url, auth, dashboard, tempo_uid, trace_id):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"skipped": "Playwright is not installed"}

    directory.mkdir(parents=True, exist_ok=True)
    dashboard_path = directory / "grafana-dashboard.png"
    explore_path = directory / "tempo-explore.png"
    pane = {
        "datasource": tempo_uid,
        "queries": [{"refId": "A", "queryType": "traceql", "query": trace_id,
                     "datasource": {"type": "tempo", "uid": tempo_uid}}],
        "range": {"from": "now-1h", "to": "now"},
    }
    query = urlencode({"schemaVersion": 1, "panes": json.dumps({"trace": pane})})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(viewport={"width": 1600, "height": 1400})
            login = context.request.post(url + "/login", data={"user": auth[0], "password": auth[1]})
            if not login.ok:
                raise RuntimeError(f"Grafana login failed with HTTP {login.status}")
            page = context.new_page()
            page.goto(url + dashboard["meta"]["url"], wait_until="domcontentloaded")
            page.get_by_text(dashboard["dashboard"]["panels"][0]["title"], exact=True).first.wait_for()
            page.wait_for_load_state("networkidle")
            page.screenshot(path=dashboard_path, full_page=True)
            page.goto(f"{url}/explore?{query}", wait_until="domcontentloaded")
            page.get_by_text("faultline.run.late_arrivals", exact=False).first.wait_for()
            page.screenshot(path=explore_path, full_page=True)
        finally:
            browser.close()
    return {"dashboard": str(dashboard_path), "explore": str(explore_path)}


def verify(args, report):
    deadline = time.monotonic() + args.timeout
    api, prom, tempo, grafana = (url.rstrip("/") for url in (
        args.api_url, args.prometheus_url, args.tempo_url, args.grafana_url))
    auth = (os.getenv("GRAFANA_ADMIN_USER", "admin"), os.getenv("GRAFANA_ADMIN_PASSWORD", "faultline_local"))

    def request(method, url, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"Deadline reached before {method} {url}")
        response = requests.request(method, url, timeout=min(remaining, 10), **kwargs)
        response.raise_for_status()
        return response

    def get(url, **kwargs):
        return request("GET", url, **kwargs)

    report["health"] = {}
    for service, url in (("api", api + "/api/runs"), ("prometheus", prom + "/-/ready"),
                         ("tempo", tempo + "/ready"), ("grafana", grafana + "/api/health")):
        response = poll(service, lambda url=url: get(url), deadline)
        report["health"][service] = response.status_code

    report["runs"] = {}
    for scenario, expected in (("late_arrivals", "review"), ("broken_source", "blocked")):
        response = request("POST", api + "/api/runs", headers={"X-Faultline": "local"},
                           json={"mode": "replay", "scenario": scenario})
        if response.status_code != 202:
            raise RuntimeError(f"{scenario} expected HTTP 202, received {response.status_code}")
        key = response.json()["id"]
        run_url = f"{api}/api/runs/{key}"

        def terminal_status():
            status = get(run_url).json()["status"]
            return status if status != "running" else None

        status = poll(scenario, terminal_status, deadline)
        report["runs"][scenario] = {"id": key, "status": status}
        if status != expected:
            raise RuntimeError(f"{scenario} ended in {status}, expected {expected}")
        trace = get(run_url + "/trace").json()
        trace_id = next((span["traceId"] for span in trace_spans(trace)
                         if span["name"] == f"faultline.run.{scenario}"), None)
        if not trace_id:
            raise RuntimeError(f"Missing trace ID for faultline.run.{scenario}")
        if not re.fullmatch("[0-9a-f]{32}", trace_id) or int(trace_id, 16) == 0:
            raise RuntimeError(f"Invalid trace ID for {scenario}")
        report["runs"][scenario]["trace_id"] = trace_id

    report["prometheus"] = poll("Prometheus API scrape", lambda: prometheus_metrics(get, prom), deadline)
    report["tempo"] = {}
    for scenario, run in report["runs"].items():
        trace_id = run["trace_id"]
        report["tempo"][scenario] = poll(
            f"Tempo trace and search for {scenario} ({trace_id})",
            lambda: tempo_trace(get, tempo, scenario, trace_id), deadline,
        )

    sources = get(grafana + "/api/datasources", auth=auth).json()
    by_name = {s["name"]: s for s in sources}
    for name in ("Prometheus", "Tempo"):
        if by_name.get(name, {}).get("type") != name.lower():
            raise RuntimeError(f"Grafana datasource {name} missing or has the wrong type")
    response = get(grafana + "/api/dashboards/uid/faultline-overview", auth=auth)
    dashboard = response.json()
    if response.status_code != 200 or dashboard["dashboard"]["uid"] != "faultline-overview":
        raise RuntimeError("Missing Grafana dashboard faultline-overview")
    report["grafana"] = {"datasources": sorted(by_name), "dashboard": dashboard["dashboard"]["uid"]}
    if args.screenshots_dir:
        report["screenshots"] = screenshots(args.screenshots_dir, grafana, auth, dashboard, by_name["Tempo"]["uid"],
                                             report["runs"]["late_arrivals"]["trace_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default="http://127.0.0.1:8731")
    parser.add_argument("--prometheus-url", default="http://127.0.0.1:9090")
    parser.add_argument("--tempo-url", default="http://127.0.0.1:3200")
    parser.add_argument("--grafana-url", default="http://127.0.0.1:3000")
    parser.add_argument("--timeout", type=float, default=120, help="Overall verification deadline in seconds")
    parser.add_argument("--screenshots-dir", type=Path)
    args = parser.parse_args()
    report = {"ok": False}
    try:
        verify(args, report)
        report["ok"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
