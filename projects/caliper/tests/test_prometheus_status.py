"""Tests for the red-flag status indicators built from Prometheus captures."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from projects.caliper.postprocess.prometheus.parser import (
    CaptureGroupResult,
    LabeledSeries,
    MetricTimeSeries,
)
from projects.caliper.postprocess.prometheus.status import (
    STATUS_OK,
    STATUS_RED,
    STATUS_UNKNOWN,
    STATUS_WARN,
    RateWindow,
    StatusIndicator,
    StatusSection,
    build_control_plane_sections,
    build_pod_resource_sections,
    build_worker_node_sections,
    classify,
    find_metric,
    overall_status,
    render_status_report,
    resolve_thresholds,
    windowed_max,
)

_BASE = datetime(2026, 1, 1, tzinfo=UTC)


def _metric(
    metric_name: str,
    series: list[LabeledSeries] | None = None,
    unit: str = "count",
) -> MetricTimeSeries:
    return MetricTimeSeries(
        metric_name=metric_name,
        description=metric_name,
        unit=unit,
        source_file="profile",
        query="",
        legend_labels=[],
        series=series or [],
    )


def _series(labels: dict[str, str], values: list[float], start: datetime = _BASE) -> LabeledSeries:
    timestamps = [start + timedelta(minutes=15 * i) for i in range(len(values))]
    return LabeledSeries(labels=labels, timestamps=timestamps, values=values)


def _group(group_name: str, metrics: list[MetricTimeSeries]) -> CaptureGroupResult:
    return CaptureGroupResult(group_name=group_name, variables={}, metrics=metrics)


# ── classify / thresholds ─────────────────────────────────────────────


def test_classify_boundaries():
    assert classify(None, 0.1, 0.5) == STATUS_UNKNOWN
    assert classify(0.05, 0.1, 0.5) == STATUS_OK
    assert classify(0.1, 0.1, 0.5) == STATUS_OK  # warn threshold is exclusive
    assert classify(0.11, 0.1, 0.5) == STATUS_WARN
    assert classify(0.51, 0.1, 0.5) == STATUS_RED
    assert classify(100.0, None, None) == STATUS_OK  # no thresholds: informational


def test_resolve_thresholds_merges_and_rejects_unknown_keys():
    thresholds = resolve_thresholds({"node_cpu_red": 0.95})
    assert thresholds["node_cpu_red"] == 0.95
    assert thresholds["node_cpu_warn"] == 0.80  # default kept

    assert resolve_thresholds(None) == resolve_thresholds({})

    try:
        resolve_thresholds({"node_cpu_redd": 0.95})
    except ValueError as exc:
        assert "node_cpu_redd" in str(exc)
    else:
        raise AssertionError("unknown threshold key must raise ValueError")


# ── worker nodes ──────────────────────────────────────────────────────


def _worker_group() -> CaptureGroupResult:
    # Memory usage series carry an `instance` label while capacity carries
    # `node` — both must resolve to the same node.
    return _group(
        "008__capture_prometheus_metrics_worker_node",
        [
            _metric(
                "worker_cpu_usage_per_node",
                [
                    _series({"node": "worker-a"}, [2.0, 14.5, 1.0]),
                    _series({"node": "worker-b"}, [1.0, 2.0]),
                ],
            ),
            _metric(
                "worker_cpu_capacity_per_node",
                [_series({"node": "worker-a"}, [16.0]), _series({"node": "worker-b"}, [16.0])],
            ),
            _metric(
                "worker_memory_usage_per_node",
                [_series({"instance": "worker-a"}, [50.0 * 1024**3])],
            ),
            _metric(
                "worker_memory_capacity_per_node",
                [_series({"node": "worker-a"}, [100.0 * 1024**3])],
            ),
        ],
    )


def test_worker_node_sections_ratio_and_label_mismatch():
    sections = build_worker_node_sections([_worker_group()], resolve_thresholds())
    assert len(sections) == 1
    section = sections[0]

    by_id_scope = {(i.id, i.scope): i for i in section.indicators}
    # worker-a peaked at 14.5/16 = 90.6% -> red
    assert by_id_scope[("node_cpu_saturation", "worker-a")].status == STATUS_RED
    assert abs(by_id_scope[("node_cpu_saturation", "worker-a")].value - 14.5 / 16) < 1e-9
    # worker-b peaked at 2/16 = 12.5% -> ok
    assert by_id_scope[("node_cpu_saturation", "worker-b")].status == STATUS_OK
    # memory: `instance`-labeled usage matched against `node`-labeled capacity
    memory = [i for i in section.indicators if i.id == "node_memory_saturation"]
    assert len(memory) == 1
    assert memory[0].scope == "worker-a"
    assert memory[0].status == STATUS_OK
    assert abs(memory[0].value - 0.5) < 1e-9


def test_worker_node_sections_empty_series_is_unknown():
    group = _group(
        "008__capture_prometheus_metrics_worker_node",
        [
            _metric("worker_cpu_usage_per_node"),  # captured, no data
            _metric("worker_cpu_capacity_per_node", [_series({"node": "worker-a"}, [16.0])]),
        ],
    )
    sections = build_worker_node_sections([group], resolve_thresholds())
    indicators = [i for i in sections[0].indicators if i.id == "node_cpu_saturation"]
    assert len(indicators) == 1
    assert indicators[0].status == STATUS_UNKNOWN
    assert indicators[0].value is None


def test_worker_node_sections_absent_capture_returns_no_section():
    assert build_worker_node_sections([_group("000__vllm", [])], resolve_thresholds()) == []


# ── control plane ─────────────────────────────────────────────────────


def test_control_plane_sections():
    # increase(...[2m]) counts: 240 per 2m window = 2 req/s mean -> red
    group = _group(
        "013__capture_prometheus_metrics_control_plane",
        [
            _metric(
                "apiserver_request_rate_5xx",
                [
                    _series({"code": "500"}, [240.0, 240.0]),
                    _series({"code": "503"}, [0.0, 0.0]),
                ],
            ),
            _metric("apiserver_inflight_requests", [_series({"requestKind": "mutating"}, [450.0])]),
            _metric("control_plane_cpu_usage", [_series({}, [8.0])]),
            _metric("control_plane_cpu_capacity", [_series({}, [16.0])]),
        ],
    )
    sections = build_control_plane_sections([group], resolve_thresholds())
    by_id = {i.id: i for i in sections[0].indicators}

    assert by_id["apiserver_5xx_rate"].status == STATUS_RED
    assert abs(by_id["apiserver_5xx_rate"].value - 2.0) < 1e-9
    assert by_id["apiserver_inflight"].status == STATUS_WARN  # 450 < 500 red
    assert by_id["control_plane_cpu"].status == STATUS_OK  # 50%


# ── pod resources ─────────────────────────────────────────────────────


def test_pod_resource_sections_flag_and_unknown_pods():
    group = _group(
        "006__capture_prometheus_metrics_resource_kuadrant",
        [
            _metric(
                "cpu_usage_cores_by_pod",
                [
                    _series({"pod": "authorino-1"}, [9.8]),
                    _series({"pod": "limitador-1"}, [0.4]),
                ],
            ),
            # limits are per container; authorino has no captured limit
            _metric(
                "cpu_limits_by_pod",
                [_series({"pod": "limitador-1", "container": "limitador"}, [1.0])],
            ),
            _metric(
                "memory_usage_bytes_by_pod",
                [_series({"pod": "limitador-1"}, [0.5 * 1024**3])],
            ),
            _metric(
                "memory_limits_by_pod",
                [_series({"pod": "limitador-1", "container": "limitador"}, [1.0 * 1024**3])],
            ),
        ],
    )
    sections = build_pod_resource_sections([group], resolve_thresholds())
    assert len(sections) == 1
    section = sections[0]
    assert section.title == "Pod usage — Kuadrant"

    # authorino: usage captured, no limit -> collapsed unknown row, not a crash
    no_limit = [i for i in section.indicators if i.label.endswith("pods without captured limits")]
    assert len(no_limit) == 1
    assert no_limit[0].status == STATUS_UNKNOWN
    assert no_limit[0].value == 9.8
    assert "authorino-1" in no_limit[0].detail
    # limitador: 0.4/1.0 = 40% -> collapsed into the ok summary row
    ok_rows = [i for i in section.indicators if i.id == "pod_cores_limit_ok"]
    assert len(ok_rows) == 1
    assert ok_rows[0].status == STATUS_OK


def test_pod_resource_sections_red_pod():
    group = _group(
        "003__capture_prometheus_metrics_resource_sim",
        [
            _metric("cpu_usage_cores_by_pod", [_series({"pod": "sim-llm-0"}, [9.5])]),
            _metric("cpu_limits_by_pod", [_series({"pod": "sim-llm-0", "container": "c"}, [10.0])]),
        ],
    )
    sections = build_pod_resource_sections([group], resolve_thresholds())
    red = [i for i in sections[0].indicators if i.scope == "sim-llm-0"]
    assert len(red) == 1
    assert red[0].status == STATUS_RED


# ── windowed_max ──────────────────────────────────────────────────────


def test_windowed_max_attributes_points_to_rate_windows():
    timestamps = [
        _BASE,
        _BASE + timedelta(minutes=10),
        _BASE + timedelta(minutes=20),
        _BASE + timedelta(minutes=40),
    ]
    metric = _metric(
        "istio_5xx_ratio",
        [LabeledSeries(labels={}, timestamps=timestamps, values=[0.1, 0.5, 0.99, 0.2])],
    )
    windows = [
        RateWindow(label="rate 64", start=_BASE, end=_BASE + timedelta(minutes=9)),
        RateWindow(
            label="rate 256", start=_BASE + timedelta(minutes=15), end=_BASE + timedelta(minutes=30)
        ),
    ]
    maxima = windowed_max(metric, windows)
    assert maxima == {"rate 64": 0.1, "rate 256": 0.99}


def test_find_metric_returns_first_match():
    group_a = _group("000__a", [_metric("m1")])
    group_b = _group("001__b", [_metric("m1"), _metric("m2")])
    assert find_metric([group_a, group_b], "m2").metric_name == "m2"
    assert find_metric([group_a, group_b], "missing") is None


# ── rendering ─────────────────────────────────────────────────────────


def test_render_status_report_writes_verdict_banner(tmp_path):
    sections = [
        StatusSection(
            id="guidellm",
            title="GuideLLM",
            indicators=[
                StatusIndicator(
                    id="error_rate",
                    label="Error rate",
                    value=0.95,
                    unit="fraction",
                    status=STATUS_RED,
                    scope="rate 256",
                ),
                StatusIndicator(
                    id="request_rate",
                    label="Request rate",
                    value=64.0,
                    unit="req/s",
                    status=STATUS_OK,
                ),
            ],
        )
    ]
    report_path = render_status_report(sections, tmp_path, "Test Status Report", report_number=3)
    assert report_path.name == "003__test_status_report.html"
    html = report_path.read_text()
    assert "status-red" in html
    assert "RED" in html
    assert "Error rate" in html
    assert "rate 256" in html


def test_overall_status_takes_worst():
    sections = [
        StatusSection(
            id="a",
            title="A",
            indicators=[
                StatusIndicator("i", "i", 1.0, "count", STATUS_WARN),
                StatusIndicator("j", "j", None, "count", STATUS_UNKNOWN),
            ],
        ),
        StatusSection(
            id="b",
            title="B",
            indicators=[StatusIndicator("k", "k", 1.0, "count", STATUS_RED)],
        ),
    ]
    assert overall_status(sections) == STATUS_RED
    assert overall_status([]) == STATUS_OK
