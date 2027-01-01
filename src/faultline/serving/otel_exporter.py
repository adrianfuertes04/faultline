"""Best-effort OTLP/HTTP JSON export for completed Faultline runs."""
import hashlib
import os

import requests

from faultline.repair.scenarios import build_otel_trace


def _service_name(override):
    return override or os.getenv("OTEL_SERVICE_NAME") or "faultline"


def _attribute(key, value):
    return {"key": key, "value": {"stringValue": value}}


def build_otlp_trace_payload(run_id, scenario, started, events, status, *, service_name=None):
    """Keep the original LangGraph scope intact and add its HTTP parent in a server scope."""
    payload = build_otel_trace(run_id, scenario, started, events, status)
    resource = payload["resourceSpans"][0]
    for attr in resource["resource"]["attributes"]:
        if attr["key"] == "service.name":
            attr["value"]["stringValue"] = _service_name(service_name)

    spans = resource["scopeSpans"][0]["spans"]
    for span in spans:
        for attr in span["attributes"]:
            value = attr["value"]
            if "intValue" in value:
                # AnyValue.int_value is a proto3 int64.
                value["intValue"] = str(value["intValue"])

    run = spans[0]
    http_id = hashlib.sha256(f"faultline-http:{run_id}".encode()).hexdigest()[:16]
    run["parentSpanId"] = http_id
    resource["scopeSpans"].append({
        "scope": {"name": "faultline.server"},
        "spans": [{
            "traceId": run["traceId"],
            "spanId": http_id,
            "name": "POST /api/runs",
            "kind": 2,
            "startTimeUnixNano": run["startTimeUnixNano"],
            "endTimeUnixNano": run["endTimeUnixNano"],
            "attributes": [
                _attribute("http.request.method", "POST"),
                _attribute("http.route", "/api/runs"),
                {"key": "http.response.status_code", "value": {"intValue": "202"}},
            ],
        }],
    })
    return payload


def build_otlp_metrics_payload(run_id, scenario, started, events, status, report=None, *, service_name=None):
    """Emit per-run increments and a duration gauge without high-cardinality run ID labels."""
    report = report or {}
    telemetry = report.get("telemetry") or {}
    ended = max((event["time"] for event in events), default=started)
    duration = telemetry.get("duration_ms", round(max(0, ended - started) * 1000))
    proposals = [attempt.get("proposal") or {} for attempt in report.get("attempts") or []]
    if not proposals:
        proposals = [(event.get("data") or {}).get("proposal") or {} for event in events]
    tokens_in = telemetry.get("prompt_tokens")
    tokens_out = telemetry.get("completion_tokens")
    if tokens_in is None:
        tokens_in = sum(int(p.get("prompt_tokens") or 0) for p in proposals)
    if tokens_out is None:
        tokens_out = sum(int(p.get("tokens") or 0) for p in proposals)
    start_ns = int(started * 1_000_000_000)
    end_ns = max(start_ns + 1, int(ended * 1_000_000_000), start_ns + int(duration) * 1_000_000)
    labels = [_attribute("faultline.scenario", scenario), _attribute("faultline.status", status)]

    def metric(name, value, unit, *, gauge=False):
        point = {"attributes": labels, "timeUnixNano": str(end_ns), "asInt": str(int(value))}
        result = {"name": f"faultline.otlp.{name}", "unit": unit}
        if gauge:
            result["gauge"] = {"dataPoints": [point]}
        else:
            point["startTimeUnixNano"] = str(start_ns)
            result["sum"] = {"aggregationTemporality": 1, "isMonotonic": True, "dataPoints": [point]}
        return result

    return {"resourceMetrics": [{
        "resource": {"attributes": [_attribute("service.name", _service_name(service_name))]},
        "scopeMetrics": [{
            "scope": {"name": "faultline.server"},
            "metrics": [
                metric("runs", 1, "{run}"),
                metric("tokens.in", tokens_in, "{token}"),
                metric("tokens.out", tokens_out, "{token}"),
                metric("duration_ms", duration, "ms", gauge=True),
            ],
        }],
    }]}


def export_run_telemetry(run_id, scenario, started, events, status, report=None, *,
                         endpoint=None, service_name=None, timeout=2.0):
    """Send each signal independently so a collector error cannot suppress the other."""
    if endpoint is None:
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    endpoint = endpoint.strip().rstrip("/")
    result = dict(enabled=bool(endpoint), trace_id=None, span_count=0,
                  traces_ok=False, metrics_ok=False, error=None)
    if not endpoint:
        return result

    errors = []
    for signal in ("traces", "metrics"):
        try:
            if signal == "traces":
                payload = build_otlp_trace_payload(run_id, scenario, started, events, status,
                                                   service_name=service_name)
                scopes = payload["resourceSpans"][0]["scopeSpans"]
                result["trace_id"] = scopes[0]["spans"][0]["traceId"]
                result["span_count"] = sum(len(scope["spans"]) for scope in scopes)
            else:
                payload = build_otlp_metrics_payload(run_id, scenario, started, events, status, report,
                                                     service_name=service_name)
            with requests.post(f"{endpoint}/v1/{signal}", json=payload, timeout=timeout,
                               allow_redirects=False) as response:
                if not 200 <= response.status_code < 300:
                    errors.append(f"{signal}: HTTP {response.status_code}")
                    continue
                if response.content:
                    partial = response.json().get("partialSuccess") or {}
                    rejected = "rejectedSpans" if signal == "traces" else "rejectedDataPoints"
                    if int(partial.get(rejected, 0)):
                        errors.append(f"{signal}: collector rejected {partial[rejected]}")
                        continue
            result[signal + "_ok"] = True
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError) as exc:
            errors.append(f"{signal}: {type(exc).__name__}")
    result["error"] = "; ".join(errors) or None
    return result
