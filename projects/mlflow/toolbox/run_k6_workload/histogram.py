"""Read the OpenShift Prometheus scrapes that bracket an MLflow replay."""

import http.client
import json
import math
import ssl
from collections import defaultdict
from time import monotonic, time
from urllib.parse import urlencode

from projects.core.dsl.utils.k8s import oc

SCRAPE_WINDOW = 45  # Three intervals of the replay PodMonitor.


def _timeout(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Prometheus scrape wait expired")
    return min(remaining, 5)


class HistogramSource:
    """Query Thanos using a short-lived service account token held in memory."""

    def __init__(self, job, deadline):
        self.query = f"mlflow_otlp_request_duration_seconds_bucket{{job={json.dumps(job)}}}"
        self.host = oc(
            "get",
            "route/thanos-querier",
            "-n",
            "openshift-monitoring",
            "-o",
            "jsonpath={.spec.host}",
            timeout_seconds=_timeout(deadline),
        ).stdout.strip()
        if not self.host:
            raise RuntimeError("Thanos route has no host")
        self.tls = ssl.create_default_context()
        ca = oc(
            "get",
            "configmap/default-ingress-cert",
            "-n",
            "openshift-config-managed",
            "--ignore-not-found",
            "-o",
            "jsonpath={.data.ca-bundle\\.crt}",
            log_stdout=False,
            timeout_seconds=_timeout(deadline),
        ).stdout.strip()
        if ca:
            self.tls.load_verify_locations(cadata=ca)
        self.token = oc(
            "create",
            "token",
            "prometheus-k8s",
            "-n",
            "openshift-monitoring",
            "--duration=15m",
            handled_secretly=True,
            timeout_seconds=_timeout(deadline),
        ).stdout.strip()
        if not self.token:
            raise RuntimeError("Prometheus service account returned no token")

    def snapshot(self, boundary, deadline, *, after=False):
        """Read the closest complete scrape per pod on the requested side of boundary."""
        query_time = min(time(), boundary + SCRAPE_WINDOW) if after else boundary
        params = urlencode(
            {
                "query": f"{self.query}[{SCRAPE_WINDOW}s]",
                "time": query_time,
                "partial_response": "false",
            }
        )
        connection = http.client.HTTPSConnection(
            self.host,
            context=self.tls,
            timeout=_timeout(deadline),
        )
        try:
            connection.request(
                "GET",
                f"/api/v1/query?{params}",
                headers={
                    "Authorization": f"Bearer {self.token}",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Thanos query returned HTTP {response.status}")
            payload = json.load(response)
        finally:
            connection.close()
        if payload.get("status") != "success" or payload["data"]["resultType"] != "matrix":
            raise RuntimeError("Thanos did not return histogram samples")

        scrapes = defaultdict(lambda: defaultdict(dict))
        bounds = defaultdict(set)
        for series in payload["data"]["result"]:
            labels = series["metric"]
            target = (labels["pod"], labels["instance"])
            bound = float(labels["le"])
            bounds[target].add(bound)
            for timestamp, raw in series["values"]:
                value = float(raw)
                if math.isfinite(value) and value >= 0 and (timestamp > boundary) == after:
                    sample = scrapes[target][timestamp]
                    if bound in sample and sample[bound] != value:
                        raise ValueError("Conflicting values for a histogram bucket")
                    sample[bound] = value

        snapshot = {}
        for target, samples in scrapes.items():
            ordered = sorted(samples, reverse=not after)
            for timestamp in ordered:
                sample = samples[timestamp]
                if math.inf in sample and sample.keys() == bounds[target] and len(sample) >= 2:
                    snapshot[target] = sample
                    break
        return snapshot


def percentiles(start, end):
    """Sum matching per-target counter deltas and interpolate classic buckets."""
    if not start or start.keys() != end.keys():
        raise ValueError("MLflow scrape targets changed during replay")
    bounds = next(iter(start.values())).keys()
    totals = dict.fromkeys(bounds, 0.0)
    for target, before in start.items():
        after = end[target]
        if before.keys() != bounds or after.keys() != bounds:
            raise ValueError("MLflow histogram bucket boundaries changed")
        previous = 0
        for bound in sorted(bounds):
            delta = after[bound] - before[bound]
            if delta < previous:
                raise ValueError("MLflow histogram counters reset or returned inconsistent deltas")
            totals[bound] += delta
            previous = delta
    if totals[math.inf] <= 0:
        raise ValueError("No MLflow requests in the replay histogram")

    results = {}
    for quantile in (50, 95, 99):
        rank = totals[math.inf] * quantile / 100
        low, count = 0, 0
        for bound, total in sorted(totals.items()):
            if rank <= total:
                estimate = (
                    low
                    if math.isinf(bound)
                    else low + (bound - low) * (rank - count) / (total - count)
                )
                results[f"mlflow_otlp_replay_p{quantile}_ms"] = 1000 * estimate
                break
            low, count = bound, total
    return results
