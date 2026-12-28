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


def snapshot(namespace, *, expected_replicas: int):
    pods = oc_get_json("pods", namespace=namespace, selector="app=collector")["items"]
    pods = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
    if len(pods) != expected_replicas:
        raise RuntimeError(f"Expected {expected_replicas} Collector pods, found {len(pods)}")

    collectors = {}
    for pod in pods:
        name = pod["metadata"]["name"]
        status = next(
            (
                container
                for container in pod.get("status", {}).get("containerStatuses", [])
                if container["name"] == "collector"
            ),
            None,
        )
        if not status or not status.get("ready"):
            raise RuntimeError(f"Collector pod {name} is not ready")
        text = oc(
            "get",
            "--raw",
            f"/api/v1/namespaces/{namespace}/pods/{name}:8888/proxy/metrics",
            log_stdout=False,
            timeout_seconds=15,
        ).stdout
        collectors[name] = {
            "metrics": parse_metrics(text),
            "restarts": status["restartCount"],
        }
    snapshot = {"collectors": collectors, "time": monotonic()}
    for field in COUNTERS.values():
        snapshot[field] = sum(collector["metrics"][field] for collector in collectors.values())
    return snapshot


def delta(first, last):
    first_collectors = first["collectors"]
    last_collectors = last["collectors"]
    if first_collectors.keys() != last_collectors.keys():
        raise RuntimeError("Collector pod set changed during replay, counters are invalid")

    result = dict.fromkeys(COUNTERS.values(), 0)
    for name, first_collector in first_collectors.items():
        last_collector = last_collectors[name]
        if first_collector["restarts"] != last_collector["restarts"]:
            raise RuntimeError(
                f"Collector pod {name} restarted during replay, counters are invalid"
            )
        first_metrics = first_collector["metrics"]
        last_metrics = last_collector["metrics"]
        for field in result:
            if field == "queue":
                result[field] += last_metrics[field]
                continue
            difference = last_metrics[field] - first_metrics[field]
            if difference < 0:
                raise RuntimeError(f"Collector counter {field} reset during replay")
            result[field] += difference

    return dict(
        result,
        collectors=len(last_collectors),
        seconds=last["time"] - first["time"],
    )


def unaccounted_spans(otel):
    return max(otel["accepted"] - otel["sent"] - otel["failed"] - otel["enqueue_failed"], 0)


def summarize(otel, k6, expected):
    def metric(key, stat="count"):
        return k6[key]["values"][stat]

    sent = metric("spans_sent")
    delivered = otel["sent"]
    return {
        "total_exported_spans_per_second": delivered / otel["seconds"],
        "otel_received_spans_per_second": otel["accepted"] / otel["seconds"],
        "otel_exported_spans": delivered,
        "otel_received_spans": otel["accepted"],
        "otel_refused_spans": otel["refused"],
        "otel_failed_spans": otel["failed"],
        "otel_enqueue_failures": otel["enqueue_failed"],
        "otel_queue_remaining": otel["queue"],
        "otel_unaccounted_spans": unaccounted_spans(otel),
        "otel_undelivered_spans": max(expected - delivered, 0),
        "otel_collector_replicas": otel["collectors"],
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
