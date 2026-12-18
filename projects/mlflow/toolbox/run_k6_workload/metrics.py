"""Compare agent exports with Collector delivery over one isolated run."""

import re
from time import monotonic

from projects.core.dsl.utils.k8s import oc, oc_get_json

COUNTERS = {
    "receiver_accepted_spans": "accepted",
    "receiver_refused_spans": "refused",
    "exporter_sent_spans": "sent",
    "exporter_send_failed_spans": "failed",
    "exporter_enqueue_failed_spans": "enqueue_failed",
    "exporter_queue_size": "queue",
}


def parse_metrics(text):
    values = dict.fromkeys(COUNTERS.values(), 0)
    if "otelcol_" not in text:
        raise ValueError("Collector telemetry unavailable")
    for key, field in COUNTERS.items():
        pattern = rf"^otelcol_{key}(?:_total)?(?:\{{[^}}]*\}})?\s+(\S+)"
        values[field] = sum(int(float(v)) for v in re.findall(pattern, text, re.MULTILINE))
    return values


def snapshot(namespace):
    pods = oc_get_json("pods", namespace=namespace, selector="app=collector")["items"]
    if len(pods) != 1:
        raise RuntimeError("Expected one Collector pod for this test")
    pod = pods[0]
    name = pod["metadata"]["name"]
    text = oc(
        "get",
        "--raw",
        f"/api/v1/namespaces/{namespace}/pods/{name}:8888/proxy/metrics",
        log_stdout=False,
        timeout_seconds=15,
    ).stdout
    return dict(
        parse_metrics(text),
        pod=name,
        restarts=pod["status"]["containerStatuses"][0]["restartCount"],
        time=monotonic(),
    )


def delta(first, last):
    if any(first[key] != last[key] for key in ("pod", "restarts")):
        raise RuntimeError("Collector restarted during replay, counters are invalid")
    result = {key: last[key] - first[key] for key in COUNTERS.values() if key != "queue"}
    if min(result.values()) < 0:
        raise RuntimeError("Collector counter reset during replay")
    return dict(result, queue=last["queue"], seconds=last["time"] - first["time"])


def summarize(otel, k6, expected):
    def metric(key, stat="count"):
        return k6[key]["values"][stat]

    sent = metric("spans_sent")
    delivered = otel["sent"]
    return {
        "otel_exported_spans_per_second": delivered / otel["seconds"],
        "otel_received_spans_per_second": otel["accepted"] / otel["seconds"],
        "otel_exported_spans": delivered,
        "otel_received_spans": otel["accepted"],
        "otel_refused_spans": otel["refused"],
        "otel_failed_spans": otel["failed"],
        "otel_enqueue_failures": otel["enqueue_failed"],
        "otel_queue_remaining": otel["queue"],
        "elapsed_seconds": otel["seconds"],
        "expected_spans": expected,
        "delivery_percent": 100 * delivered / expected,
        "k6_spans": sent,
        "k6_spans_per_second": metric("spans_sent", "rate"),
        "k6_batches_per_second": metric("batches", "rate"),
        "k6_batches": metric("batches"),
        "k6_avg_spans_per_batch": metric("spans_per_batch", "avg"),
        "k6_p95_spans_per_batch": metric("spans_per_batch", "p(95)"),
        "k6_batch_p95_ms": metric("batch_latency_ms", "p(95)"),
        "k6_lag_p95_ms": metric("replay_lag_ms", "p(95)"),
        "k6_span_errors": metric("span_errors"),
        "k6_dropped_spans": k6.get("spans_dropped", {}).get("values", {}).get("count", 0),
        "k6_sessions": metric("iterations"),
    }
