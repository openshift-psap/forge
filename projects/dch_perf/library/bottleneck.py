"""Bottleneck classifier §12.4 — maps resource truth to decision table.

Uses monitor CSV (1s cgroup) + Prometheus to classify each rung as:
  cpu-bound, network-bound, memory-bound, backend-bound, metadata-bound, not saturated.

Thresholds from test-plan §12.4; throttling >5% invalidates default overhead (§6.4).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ResourceSample:
    cpu_mean: float  # cores
    cpu_p95: float
    cpu_throttle_ratio: float  # cfs_throttled / periods
    mem_used_ratio: float  # vs limit
    net_rx_gbps: float
    net_tx_gbps: float
    node_net_gbps: float
    flight_cpu: float
    backend_cpu: float
    meta_p95_ms: float | None = None


def classify(sample: ResourceSample) -> str:
    """Return bottleneck label per §12.4 decision table."""
    if sample.cpu_throttle_ratio > 0.05:
        return "cpu-throttled (invalid default overhead §6.4)"
    if sample.cpu_mean > 0.8 or sample.cpu_p95 > 0.95:
        return "cpu-bound"
    if sample.mem_used_ratio > 0.8:
        return "memory-bound"
    if sample.node_net_gbps > 0 and (
        sample.net_rx_gbps / sample.node_net_gbps > 0.7
        or sample.net_tx_gbps / sample.node_net_gbps > 0.7
    ):
        return "network-bound"
    if sample.meta_p95_ms is not None and sample.meta_p95_ms > 10.0:
        # metadata p95 >10% of total p95 is metadata-bound (§12.4)
        return "metadata-bound"
    if sample.backend_cpu > 0.7 and sample.flight_cpu < 0.5:
        return "backend-bound"
    return "not saturated"


def gate_pass(
    tps: float | None,
    p95_ms: float | None,
    error_rate: float,
    throttling: float,
    direct_p95: float | None = None,
) -> tuple[bool, str]:
    """Gate criteria §13.5: error <0.1%, overhead ≤ max(50ms, 2×direct), throttling <1%."""
    if error_rate >= 0.001:
        return False, f"error {error_rate:.2%} >=0.1%"
    if throttling >= 0.01:
        return False, f"throttling {throttling:.2%} >=1% at C=16"
    if tps is None or p95_ms is None:
        return False, "no completion"
    if direct_p95 is not None:
        allowed = max(50.0, 2.0 * direct_p95)
        overhead = p95_ms - direct_p95
        if overhead > allowed:
            return False, f"overhead {overhead:.1f}ms > max(50ms,2×direct)={allowed:.1f}ms"
    return True, "pass"
