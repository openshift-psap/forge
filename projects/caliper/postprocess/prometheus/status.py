"""Red-flag status indicators computed from captured Prometheus metrics.

This module builds "test status" sections — tables of StatusIndicator rows
flagging red conditions (node saturation, control-plane pressure, pods at
their limits) — from the offline Prometheus captures parsed by
``projects.caliper.postprocess.prometheus.parser``.

It is deliberately generic: it knows about the shared metric profiles in
``projects/cluster/metrics`` (worker_node, control_plane, resource_limits),
not about any specific project. Project plugins (guidellm, ag_praxis, ...)
compose these sections into their own test status reports and add their
project-specific indicators on top.

Thresholds default to ``DEFAULT_STATUS_THRESHOLDS`` and can be overridden
through the plugin settings (``test_status_thresholds`` key), e.g.::

    postprocess:
      visualize:
        plugin_settings:
          test_status_thresholds:
            error_rate_red: 0.05

Every indicator builder treats a metric that was captured but returned no
data as status ``unknown`` — a missing capture is never silently skipped
nor does it crash the report.
"""

from __future__ import annotations

import html as html_module
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean

import plotly.graph_objects as go

from projects.caliper.postprocess.helpers.visualization_utils import (
    create_report_filename,
    create_report_title_display,
    save_figure,
)
from projects.caliper.postprocess.prometheus.parser import (
    CaptureGroupResult,
    LabeledSeries,
    MetricTimeSeries,
)
from projects.caliper.postprocess.prometheus.report import assemble_report

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_RED = "red"
STATUS_UNKNOWN = "unknown"

_STATUS_ORDER = {STATUS_OK: 0, STATUS_UNKNOWN: 1, STATUS_WARN: 2, STATUS_RED: 3}

# The apiserver_request_rate_* metrics in projects/cluster/metrics/control_plane.yaml
# are `increase(...[2m])` counts; dividing by the query window converts them to req/s.
APISERVER_RATE_WINDOW_SECONDS = 120.0


@dataclass(frozen=True)
class StatusIndicator:
    """One row of a status table: a measured value checked against thresholds."""

    id: str
    label: str
    value: float | None
    unit: str
    status: str
    threshold: str = ""
    detail: str = ""
    scope: str = ""

    @property
    def sort_key(self) -> int:
        return _STATUS_ORDER.get(self.status, _STATUS_ORDER[STATUS_UNKNOWN])


@dataclass
class StatusSection:
    """A titled group of indicators, with optional inline figures."""

    id: str
    title: str
    indicators: list[StatusIndicator] = field(default_factory=list)
    figures: list[tuple[str, go.Figure]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RateWindow:
    """A time window attributing metric points to a benchmark rate step."""

    label: str
    start: datetime
    end: datetime


DEFAULT_STATUS_THRESHOLDS: dict[str, float | None] = {
    # guidellm benchmarks
    "error_rate_warn": 0.001,
    "error_rate_red": 0.01,
    "ttft_p95_warn": None,
    "ttft_p95_red": None,
    "tpot_p95_warn": None,
    "tpot_p95_red": None,
    # control plane
    "apiserver_5xx_rate_warn": 0.0,
    "apiserver_5xx_rate_red": 1.0,
    "apiserver_inflight_warn": 200.0,
    "apiserver_inflight_red": 500.0,
    "control_plane_cpu_warn": 0.70,
    "control_plane_cpu_red": 0.90,
    # worker nodes
    "node_cpu_warn": 0.80,
    "node_cpu_red": 0.90,
    "node_memory_warn": 0.85,
    "node_memory_red": 0.95,
    # pod usage vs limits
    "pod_cpu_limit_warn": 0.80,
    "pod_cpu_limit_red": 0.90,
    "pod_memory_limit_warn": 0.80,
    "pod_memory_limit_red": 0.90,
    # gateway / praxis-specific
    "istio_5xx_ratio_warn": 0.001,
    "istio_5xx_ratio_red": 0.01,
    "kuadrant_error_rate_warn": None,
    "kuadrant_error_rate_red": 0.0,
    "shim_reload_failure_warn": None,
    "shim_reload_failure_red": 0.0,
    "flowcontrol_rejected_warn": None,
    "flowcontrol_rejected_red": 0.0,
    "authorino_cpu_warn": 2.0,
    "authorino_cpu_red": 4.0,
}


def resolve_thresholds(overrides: dict[str, float] | None = None) -> dict[str, float | None]:
    """Merge DEFAULT_STATUS_THRESHOLDS with per-run overrides.

    Unknown override keys raise ValueError: a typo'd threshold name must fail
    loudly instead of being silently ignored.
    """
    thresholds = dict(DEFAULT_STATUS_THRESHOLDS)
    if not overrides:
        return thresholds

    unknown = set(overrides) - set(thresholds)
    if unknown:
        raise ValueError(
            f"Unknown test_status_thresholds keys: {sorted(unknown)}. "
            f"Valid keys: {sorted(thresholds)}"
        )

    thresholds.update(overrides)
    return thresholds


def classify(value: float | None, warn: float | None, red: float | None) -> str:
    """Classify a value against warn/red thresholds (None-safe)."""
    if value is None:
        return STATUS_UNKNOWN
    if red is not None and value > red:
        return STATUS_RED
    if warn is not None and value > warn:
        return STATUS_WARN
    return STATUS_OK


def find_metric(
    group_results: list[CaptureGroupResult], metric_name: str
) -> MetricTimeSeries | None:
    """Return the metric by name from the first group that captured it."""
    for group in group_results:
        for metric in group.metrics:
            if metric.metric_name == metric_name:
                return metric
    return None


def _has_any_metric(group_results: list[CaptureGroupResult], names: tuple[str, ...]) -> bool:
    return any(m.metric_name in names for g in group_results for m in g.metrics)


def series_stat(metric: MetricTimeSeries | None, agg: str = "max") -> float | None:
    """Aggregate every point of every series of a metric."""
    if metric is None or not metric.series:
        return None
    values = [v for s in metric.series for v in s.values]
    if not values:
        return None
    if agg == "mean":
        return fmean(values)
    return max(values)


def node_key(labels: dict[str, str]) -> str:
    """Node identity across metrics: memory usage series carry `instance`, others `node`."""
    return labels.get("node") or labels.get("instance") or ""


def per_label_stat(
    metric: MetricTimeSeries | None, label_key: str, agg: str = "max"
) -> dict[str, float]:
    """Aggregate the points of each series, keyed by one of its labels."""
    if metric is None:
        return {}
    stats: dict[str, float] = {}
    for s in metric.series:
        key = s.labels.get(label_key, "")
        if not key or not s.values:
            continue
        value = fmean(s.values) if agg == "mean" else max(s.values)
        stats[key] = max(stats.get(key, value), value)
    return stats


def pod_limits(metric: MetricTimeSeries | None) -> dict[str, float]:
    """Per-pod limit: limits series are per container, summed per pod."""
    if metric is None:
        return {}
    limits: dict[str, float] = {}
    for s in metric.series:
        pod = s.labels.get("pod", "")
        if not pod or not s.values:
            continue
        limits[pod] = limits.get(pod, 0.0) + max(s.values)
    return limits


def _coerce_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts


def windowed_max(
    metric: MetricTimeSeries | None, rate_windows: list[RateWindow]
) -> dict[str, float]:
    """Max metric value inside each rate window, keyed by window label."""
    if metric is None or not rate_windows:
        return {}
    maxima: dict[str, float] = {}
    for s in metric.series:
        for label, value in windowed_max_series(s, rate_windows).items():
            maxima[label] = max(maxima.get(label, value), value)
    return maxima


def windowed_max_series(series: LabeledSeries, rate_windows: list[RateWindow]) -> dict[str, float]:
    """Max value of one series inside each rate window, keyed by window label."""
    if not rate_windows:
        return {}
    windows = [(w.label, _coerce_utc(w.start), _coerce_utc(w.end)) for w in rate_windows]
    maxima: dict[str, float] = {}
    for ts, value in zip(series.timestamps, series.values, strict=True):
        ts = _coerce_utc(ts)
        for label, start, end in windows:
            if start <= ts <= end:
                maxima[label] = max(maxima.get(label, value), value)
    return maxima


def windowed_total_max(
    metric: MetricTimeSeries | None, rate_windows: list[RateWindow]
) -> dict[str, float]:
    """Max of the per-timestamp series total (series summed, then max) per rate window.

    For multi-series metrics (eg one series per response code), the total at a
    timestamp is the meaningful value, not any single series.
    """
    if metric is None or not rate_windows:
        return {}
    windows = [(w.label, _coerce_utc(w.start), _coerce_utc(w.end)) for w in rate_windows]
    totals: dict[str, dict[datetime, float]] = {}
    for s in metric.series:
        for ts, value in zip(s.timestamps, s.values, strict=True):
            ts = _coerce_utc(ts)
            for label, start, end in windows:
                if start <= ts <= end:
                    totals.setdefault(label, {})
                    totals[label][ts] = totals[label].get(ts, 0.0) + value
    return {label: max(by_ts.values()) for label, by_ts in totals.items() if by_ts}


def overall_status(sections: list[StatusSection]) -> str:
    """Worst indicator status across all sections."""
    worst = STATUS_OK
    for section in sections:
        for indicator in section.indicators:
            if indicator.sort_key > _STATUS_ORDER[worst]:
                worst = indicator.status
    return worst


# ── Section builders ──────────────────────────────────────────────────


def build_control_plane_sections(
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
    rate_windows: list[RateWindow] | None = None,
) -> list[StatusSection]:
    """Control-plane health: apiserver 5xx rate, inflight requests, node CPU."""
    core = (
        "apiserver_request_rate_5xx",
        "apiserver_inflight_requests",
        "control_plane_cpu_usage",
    )
    if not _has_any_metric(group_results, core):
        return []

    section = StatusSection(id="control_plane", title="Control plane")

    rate_5xx = find_metric(group_results, "apiserver_request_rate_5xx")
    if rate_5xx is not None:
        # The metric has one series per response code: sum the per-series
        # stats instead of flattening all points (which would average codes out).
        series_means = [fmean(s.values) for s in rate_5xx.series if s.values]
        series_maxes = [max(s.values) for s in rate_5xx.series if s.values]
        mean_count = sum(series_means) if series_means else None
        peak_count = sum(series_maxes) if series_maxes else None
        value = mean_count / APISERVER_RATE_WINDOW_SECONDS if mean_count is not None else None
        status = classify(
            value, thresholds["apiserver_5xx_rate_warn"], thresholds["apiserver_5xx_rate_red"]
        )
        detail = ""
        if value is not None and status != STATUS_OK:
            codes = {
                s.labels.get("code", "?"): fmean(s.values)
                for s in rate_5xx.series
                if s.values and s.labels.get("code", "?") not in ("?",)
            }
            dominant = max(codes, key=codes.get) if codes else "?"
            peak = peak_count / APISERVER_RATE_WINDOW_SECONDS if peak_count is not None else 0.0
            detail = (
                f"apiserver 5xx (mean over capture window, dominant code {dominant}); "
                f"peak {peak:.2f} req/s"
            )
        section.indicators.append(
            StatusIndicator(
                id="apiserver_5xx_rate",
                label="API server 5xx request rate",
                value=value,
                unit="req/s",
                status=status,
                threshold="warn > "
                + _fmt(thresholds["apiserver_5xx_rate_warn"])
                + " req/s, red > "
                + _fmt(thresholds["apiserver_5xx_rate_red"])
                + " req/s",
                detail=detail,
            )
        )
        # Per-rate drilldown when the headline indicator is flagged.
        if status != STATUS_OK and rate_windows:
            for label, peak in windowed_total_max(rate_5xx, rate_windows).items():
                per_rate = peak / APISERVER_RATE_WINDOW_SECONDS
                section.indicators.append(
                    StatusIndicator(
                        id="apiserver_5xx_rate",
                        label="API server 5xx request rate",
                        value=per_rate,
                        unit="req/s",
                        status=classify(
                            per_rate,
                            thresholds["apiserver_5xx_rate_warn"],
                            thresholds["apiserver_5xx_rate_red"],
                        ),
                        threshold="rate-window peak",
                        detail="peak total 5xx within the benchmark rate window",
                        scope=label,
                    )
                )
        if rate_5xx.series:
            section.figures.append(("API server 5xx rate over time", _rate_metric_figure(rate_5xx)))

    inflight = find_metric(group_results, "apiserver_inflight_requests")
    if inflight is not None:
        value = series_stat(inflight, agg="max")
        section.indicators.append(
            StatusIndicator(
                id="apiserver_inflight",
                label="API server inflight requests (peak)",
                value=value,
                unit="requests",
                status=classify(
                    value,
                    thresholds["apiserver_inflight_warn"],
                    thresholds["apiserver_inflight_red"],
                ),
                threshold=f"warn > {thresholds['apiserver_inflight_warn']:g}, "
                f"red > {thresholds['apiserver_inflight_red']:g}",
            )
        )

    cpu_usage = find_metric(group_results, "control_plane_cpu_usage")
    cpu_capacity = find_metric(group_results, "control_plane_cpu_capacity")
    if cpu_usage is not None and cpu_capacity is not None:
        usage = series_stat(cpu_usage)
        capacity = series_stat(cpu_capacity)
        value = usage / capacity if usage is not None and capacity else None
        section.indicators.append(
            StatusIndicator(
                id="control_plane_cpu",
                label="Control-plane CPU usage vs capacity",
                value=value,
                unit="fraction",
                status=classify(
                    value, thresholds["control_plane_cpu_warn"], thresholds["control_plane_cpu_red"]
                ),
                threshold=f"warn > {thresholds['control_plane_cpu_warn']:.0%}, "
                f"red > {thresholds['control_plane_cpu_red']:.0%}",
                detail=f"peak {usage:.1f} of {capacity:.0f} cores"
                if usage is not None and capacity
                else "",
            )
        )

    return [section]


def build_worker_node_sections(
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
    rate_windows: list[RateWindow] | None = None,
) -> list[StatusSection]:
    """Worker-node saturation: per-node CPU and memory usage vs capacity."""
    if not _has_any_metric(
        group_results, ("worker_cpu_usage_per_node", "worker_memory_usage_per_node")
    ):
        return []

    section = StatusSection(id="worker_nodes", title="Worker nodes")

    cpu_usage = find_metric(group_results, "worker_cpu_usage_per_node")
    cpu_capacity = find_metric(group_results, "worker_cpu_capacity_per_node")
    _add_node_ratio_indicators(
        section,
        usage_metric=cpu_usage,
        capacity_metric=cpu_capacity,
        indicator_id="node_cpu_saturation",
        label="Worker node CPU usage vs capacity",
        warn=thresholds["node_cpu_warn"],
        red=thresholds["node_cpu_red"],
        unit="cores",
        rate_windows=rate_windows,
    )

    mem_usage = find_metric(group_results, "worker_memory_usage_per_node")
    mem_capacity = find_metric(group_results, "worker_memory_capacity_per_node")
    _add_node_ratio_indicators(
        section,
        usage_metric=mem_usage,
        capacity_metric=mem_capacity,
        indicator_id="node_memory_saturation",
        label="Worker node memory usage vs capacity",
        warn=thresholds["node_memory_warn"],
        red=thresholds["node_memory_red"],
        unit="bytes",
        rate_windows=rate_windows,
    )

    if cpu_usage is not None and cpu_capacity is not None and cpu_usage.series:
        fig = _node_ratio_figure(cpu_usage, cpu_capacity, "Worker node CPU usage / capacity")
        if fig is not None:
            section.figures.append(("Per-node CPU usage vs capacity", fig))

    return [section]


def _add_node_ratio_indicators(
    section: StatusSection,
    usage_metric: MetricTimeSeries | None,
    capacity_metric: MetricTimeSeries | None,
    indicator_id: str,
    label: str,
    warn: float | None,
    red: float | None,
    unit: str,
    rate_windows: list[RateWindow] | None = None,
) -> None:
    if usage_metric is None and capacity_metric is None:
        return

    if usage_metric is None or capacity_metric is None:
        section.indicators.append(
            StatusIndicator(
                id=indicator_id,
                label=label,
                value=None,
                unit="fraction",
                status=STATUS_UNKNOWN,
                detail="usage or capacity metric not captured",
            )
        )
        return

    usage_series_by_node: dict[str, LabeledSeries] = {
        node_key(s.labels): s for s in usage_metric.series if s.values and node_key(s.labels)
    }
    capacity_per_node = {
        node_key(s.labels): max(s.values)
        for s in capacity_metric.series
        if s.values and node_key(s.labels)
    }

    if not usage_series_by_node:
        detail = "no usage data captured" if capacity_per_node else "no data captured"
        section.indicators.append(
            StatusIndicator(
                id=indicator_id,
                label=label,
                value=None,
                unit="fraction",
                status=STATUS_UNKNOWN,
                detail=detail,
            )
        )
        return

    for node in sorted(usage_series_by_node):
        series = usage_series_by_node[node]
        usage = max(series.values)
        capacity = capacity_per_node.get(node)
        value = usage / capacity if capacity else None
        status = classify(value, warn, red)
        section.indicators.append(
            StatusIndicator(
                id=indicator_id,
                label=label,
                value=value,
                unit="fraction",
                status=status,
                threshold=f"warn > {warn:.0%}, red > {red:.0%}",
                detail=_usage_detail(usage, capacity, unit),
                scope=node,
            )
        )
        # Per-rate drilldown when the node's headline indicator is flagged.
        if status != STATUS_OK and rate_windows and capacity:
            for window_label, window_peak in windowed_max_series(series, rate_windows).items():
                section.indicators.append(
                    StatusIndicator(
                        id=indicator_id,
                        label=label,
                        value=window_peak / capacity,
                        unit="fraction",
                        status=classify(window_peak / capacity, warn, red),
                        threshold="rate-window peak",
                        detail="peak usage within the benchmark rate window",
                        scope=f"{node} / {window_label}",
                    )
                )

    missing = sorted(set(capacity_per_node) - set(usage_series_by_node))
    if missing:
        section.notes.append(f"No usage data for node(s): {', '.join(missing)} ({indicator_id}).")


def build_pod_resource_sections(
    group_results: list[CaptureGroupResult],
    thresholds: dict[str, float | None],
    rate_windows: list[RateWindow] | None = None,
) -> list[StatusSection]:
    """Pod CPU/memory usage vs captured limits, for every resource_* capture group."""
    sections = []
    for group in group_results:
        metrics_by_name = {m.metric_name: m for m in group.metrics}
        pairs = [
            (
                "cpu_usage_cores_by_pod",
                "cpu_limits_by_pod",
                "CPU usage vs limit",
                thresholds["pod_cpu_limit_warn"],
                thresholds["pod_cpu_limit_red"],
                "cores",
            ),
            (
                "memory_usage_bytes_by_pod",
                "memory_limits_by_pod",
                "Memory usage vs limit",
                thresholds["pod_memory_limit_warn"],
                thresholds["pod_memory_limit_red"],
                "bytes",
            ),
        ]
        indicators: list[StatusIndicator] = []
        for usage_name, limits_name, label, warn, red, unit in pairs:
            usage = metrics_by_name.get(usage_name)
            limits = metrics_by_name.get(limits_name)
            if usage is None and limits is None:
                continue
            indicators += _pod_pair_indicators(
                group.group_name, usage, limits, label, warn, red, unit
            )
        if not indicators:
            continue
        sections.append(
            StatusSection(
                id=_group_slug(group.group_name),
                title=f"Pod usage — {_group_display_name(group.group_name)}",
                indicators=indicators,
                notes=[
                    "Pods captured without limits are listed as unknown.",
                ],
            )
        )
    return sections


def _pod_pair_indicators(
    group_name: str,
    usage: MetricTimeSeries | None,
    limits: MetricTimeSeries | None,
    label: str,
    warn: float | None,
    red: float | None,
    unit: str,
) -> list[StatusIndicator]:
    if usage is None:
        return [
            StatusIndicator(
                id=f"pod_{unit}_limit",
                label=label,
                value=None,
                unit="fraction",
                status=STATUS_UNKNOWN,
                detail="usage metric not captured",
                scope=_group_display_name(group_name),
            )
        ]

    usage_per_pod = per_label_stat(usage, "pod", agg="max")
    limits_per_pod = pod_limits(limits)

    if not usage_per_pod:
        return [
            StatusIndicator(
                id=f"pod_{unit}_limit",
                label=label,
                value=None,
                unit="fraction",
                status=STATUS_UNKNOWN,
                detail="no data captured",
                scope=_group_display_name(group_name),
            )
        ]

    indicators: list[StatusIndicator] = []
    ok_pods = 0
    ok_max_ratio = 0.0
    no_limit_pods: dict[str, float] = {}
    for pod in sorted(usage_per_pod):
        used = usage_per_pod[pod]
        limit = limits_per_pod.get(pod)
        if limit is None:
            no_limit_pods[pod] = used
            continue
        ratio = used / limit if limit else None
        status = classify(ratio, warn, red)
        if status == STATUS_OK:
            ok_pods += 1
            ok_max_ratio = max(ok_max_ratio, ratio or 0.0)
            continue
        indicators.append(
            StatusIndicator(
                id=f"pod_{unit}_limit",
                label=label,
                value=ratio,
                unit="fraction",
                status=status,
                threshold=f"warn > {warn:.0%}, red > {red:.0%}",
                detail=f"peak usage {_fmt_quantity(used, unit)} of "
                f"{_fmt_quantity(limit, unit)} limit",
                scope=pod,
            )
        )

    if no_limit_pods:
        # Collapse pods captured without limits into one row (authorino-style
        # captures have no limits at all): name the highest-usage pod so a
        # hot pod stays visible without one row per idle pod.
        top_pod = max(no_limit_pods, key=no_limit_pods.get)
        indicators.append(
            StatusIndicator(
                id=f"pod_{unit}_limit",
                label=f"{label} — pods without captured limits",
                value=no_limit_pods[top_pod],
                unit=unit,
                status=STATUS_UNKNOWN,
                detail=f"{len(no_limit_pods)} pod(s) captured without limits; "
                f"highest: {top_pod} "
                f"({_fmt_quantity(no_limit_pods[top_pod], unit)} peak usage)",
                scope=_group_display_name(group_name),
            )
        )

    if ok_pods:
        indicators.append(
            StatusIndicator(
                id=f"pod_{unit}_limit_ok",
                label=f"{label} — other pods",
                value=ok_max_ratio,
                unit="fraction",
                status=STATUS_OK,
                detail=f"{ok_pods} pod(s) below thresholds, max ratio {ok_max_ratio:.0%}",
                scope=_group_display_name(group_name),
            )
        )
    return indicators


# ── Figures ───────────────────────────────────────────────────────────


def _rate_metric_figure(metric: MetricTimeSeries) -> go.Figure:
    fig = go.Figure()
    for s in metric.series:
        code = s.labels.get("code", node_key(s.labels) or "total")
        fig.add_trace(
            go.Scatter(
                x=list(s.timestamps),
                y=[v / APISERVER_RATE_WINDOW_SECONDS for v in s.values],
                mode="lines",
                name=str(code),
            )
        )
    fig.update_layout(
        title=metric.description or metric.metric_name,
        yaxis_title="req/s",
        xaxis_title="time",
    )
    return fig


def _node_ratio_figure(
    usage: MetricTimeSeries, capacity: MetricTimeSeries, title: str
) -> go.Figure | None:
    capacity_per_node = {
        node_key(s.labels): max(s.values)
        for s in capacity.series
        if s.values and node_key(s.labels)
    }

    fig = go.Figure()
    plotted = False
    for s in usage.series:
        node = node_key(s.labels)
        cap = capacity_per_node.get(node)
        if not cap or not s.values:
            continue
        fig.add_trace(
            go.Scatter(
                x=list(s.timestamps),
                y=[v / cap for v in s.values],
                mode="lines",
                name=node,
            )
        )
        plotted = True
    if not plotted:
        return None
    fig.update_layout(title=title, yaxis_title="usage / capacity", yaxis_range=[0, 1.2])
    return fig


# ── Rendering ─────────────────────────────────────────────────────────


STATUS_CSS = """
.status-banner { padding: 10px 16px; border-radius: 6px; display: inline-block; font-size: 1.2em; margin-bottom: 16px; }
.status-red { background: #f8d7da; color: #721c24; border: 1px solid #f5c6cb; }
.status-warn { background: #fff3cd; color: #856404; border: 1px solid #ffeeba; }
.status-ok { background: #d4edda; color: #155724; border: 1px solid #c3e6cb; }
.status-unknown { background: #e2e3e5; color: #383d41; border: 1px solid #d6d8db; }
.indicator-table { border-collapse: collapse; font-size: 0.9em; margin-top: 8px; }
.indicator-table th, .indicator-table td { border: 1px solid #ddd; padding: 4px 8px; text-align: left; }
.indicator-table th { background: #f5f5f5; }
td.status-red { background: #f8d7da; color: #721c24; font-weight: bold; }
td.status-warn { background: #fff3cd; color: #856404; }
td.status-ok { color: #155724; }
td.status-unknown { color: #888; font-style: italic; }
.status-note { color: #555; font-size: 0.9em; margin-top: 4px; }
"""

_VERDICT_LABELS = {
    STATUS_RED: "RED — red indicators found",
    STATUS_WARN: "WARN — warning indicators found",
    STATUS_OK: "OK — no red or warning indicators",
    STATUS_UNKNOWN: "UNKNOWN — no indicator data",
}


def render_status_report(
    sections: list[StatusSection],
    output_dir: str | Path,
    report_title: str,
    report_number: int | None = None,
) -> Path:
    """Render the status sections into a single HTML report page."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    verdict = overall_status(sections)
    banner = (
        f'<h2 class="status-banner status-{verdict}">'
        f"{html_module.escape(_VERDICT_LABELS[verdict])}</h2>"
    )

    html_sections = [banner, _render_summary_table(sections)]
    for section in sections:
        html_sections.append(_render_section(section, output_dir, report_number))

    report_html = assemble_report(
        create_report_title_display(report_title), html_sections, extra_css=STATUS_CSS
    )
    report_path = output_dir / create_report_filename(report_title, report_number)
    report_path.write_text(report_html, encoding="utf-8")
    return report_path


def _render_summary_table(sections: list[StatusSection]) -> str:
    flagged = [
        (section, indicator)
        for section in sections
        for indicator in section.indicators
        if indicator.status in (STATUS_RED, STATUS_WARN)
    ]
    if not flagged:
        return (
            '<div class="metric-section"><h2>Summary</h2>'
            '<p class="no-data">No warning or red indicators.</p></div>'
        )
    flagged.sort(key=lambda pair: -pair[1].sort_key)
    rows = "\n".join(
        _indicator_row(indicator, context=section.title) for section, indicator in flagged
    )
    return (
        f'<div class="metric-section"><h2>Summary — flagged indicators</h2>'
        f'<table class="indicator-table">'
        f"<tr><th>Configuration</th><th>Indicator</th><th>Scope</th><th>Value</th><th>Status</th>"
        f"<th>Threshold</th><th>Detail</th></tr>"
        f"{rows}</table></div>"
    )


def _render_section(section: StatusSection, output_dir: Path, report_number: int | None) -> str:
    parts = ['<div class="metric-section">', f"<h2>{html_module.escape(section.title)}</h2>"]

    if section.indicators:
        rows = "\n".join(_indicator_row(i) for i in section.indicators)
        parts.append(
            f'<table class="indicator-table">'
            f"<tr><th>Indicator</th><th>Scope</th><th>Value</th><th>Status</th>"
            f"<th>Threshold</th><th>Detail</th></tr>"
            f"{rows}</table>"
        )
    else:
        parts.append('<p class="no-data">No indicators.</p>')

    for note in section.notes:
        parts.append(f'<p class="status-note">{html_module.escape(note)}</p>')

    for caption, fig in section.figures:
        filename = f"{section.id}_{_slugify(caption)}"
        asset_dir = output_dir / "status_assets" / section.id
        asset_dir.mkdir(parents=True, exist_ok=True)
        save_figure(fig, asset_dir, filename, as_image=True)
        save_figure(fig, asset_dir, filename, as_image=False)
        parts.append(f"<h3>{html_module.escape(caption)}</h3>")
        parts.append(fig.to_html(include_plotlyjs=False, full_html=False))

    parts.append("</div>")
    return "\n".join(parts)


def _indicator_row(indicator: StatusIndicator, context: str = "") -> str:
    context_cell = f"<td>{html_module.escape(context)}</td>" if context else ""
    return (
        f"<tr>"
        f"{context_cell}"
        f"<td>{html_module.escape(indicator.label)}</td>"
        f"<td>{html_module.escape(indicator.scope)}</td>"
        f"<td>{_fmt_indicator_value(indicator)}</td>"
        f'<td class="status-{indicator.status}">{indicator.status.upper()}</td>'
        f"<td>{html_module.escape(indicator.threshold)}</td>"
        f"<td>{html_module.escape(indicator.detail)}</td>"
        f"</tr>"
    )


def _fmt_indicator_value(indicator: StatusIndicator) -> str:
    if indicator.value is None:
        return "—"
    if indicator.unit == "fraction":
        return f"{indicator.value:.1%}"
    if indicator.unit == "bytes":
        return _fmt_quantity(indicator.value, "bytes")
    if indicator.unit == "cores":
        return f"{indicator.value:.2f} cores"
    if indicator.unit == "req/s":
        return f"{indicator.value:.2f} req/s"
    if indicator.unit in ("requests", "count", "objects"):
        return f"{indicator.value:,.0f} {indicator.unit}"
    return f"{indicator.value:.4g} {indicator.unit}".strip()


def _fmt_quantity(value: float, unit: str) -> str:
    if unit == "bytes":
        gib = value / 1024**3
        return f"{gib:.2f} GiB"
    return f"{value:.2f} {unit}"


def _fmt(value: float | None) -> str:
    return "—" if value is None else f"{value:g}"


_GROUP_PREFIX_RE = re.compile(r"^\d+__capture_prometheus_metrics_")


def _usage_detail(usage: float, capacity: float | None, unit: str) -> str:
    if not capacity:
        return f"peak usage {_fmt_quantity(usage, unit)}, no capacity captured"
    return f"peak {_fmt_quantity(usage, unit)} of {_fmt_quantity(capacity, unit)} capacity"


def _slugify(text: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")


def _group_slug(group_name: str) -> str:
    """Filesystem-friendly name, eg '005__capture_prometheus_metrics_resource_kuadrant' -> 'resource_kuadrant'."""
    stripped = _GROUP_PREFIX_RE.sub("", group_name)
    return stripped.replace("-", "_").replace("/", "_")


def _group_display_name(group_name: str) -> str:
    """Human-friendly name, eg '005__capture_prometheus_metrics_resource_kuadrant' -> 'Kuadrant'."""
    stripped = _GROUP_PREFIX_RE.sub("", group_name).removeprefix("resource_")
    return stripped.replace("-", " ").replace("_", " ").title()
