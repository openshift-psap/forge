"""Tests for the composed ag_praxis test status report."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from projects.ag_praxis.postprocess.ag_praxis.plugin import AgPraxisPlugin
from projects.ag_praxis.postprocess.ag_praxis.test_status import (
    PRAXIS_STATUS_THRESHOLDS,
    build_praxis_status_sections,
    generate_composed_test_status_report,
    resolve_praxis_thresholds,
)
from projects.caliper.engine.model import (
    BaseTestNode,
    UnifiedResultRecord,
    UnifiedRunModel,
)
from projects.caliper.postprocess.prometheus.parser import (
    CaptureGroupResult,
    LabeledSeries,
    MetricTimeSeries,
)
from projects.caliper.postprocess.prometheus.status import STATUS_RED, STATUS_UNKNOWN

_TS = [datetime(2026, 1, 1, tzinfo=UTC)]


def _metric(metric_name: str, series: list[LabeledSeries] | None = None) -> MetricTimeSeries:
    return MetricTimeSeries(
        metric_name=metric_name,
        description=metric_name,
        unit="count",
        source_file="profile",
        query="",
        legend_labels=[],
        series=series or [],
    )


def _series(labels: dict[str, str], values: list[float]) -> LabeledSeries:
    return LabeledSeries(labels=labels, timestamps=_TS * len(values), values=values)


def _group(group_name: str, metrics: list[MetricTimeSeries]) -> CaptureGroupResult:
    return CaptureGroupResult(group_name=group_name, variables={}, metrics=metrics)


def _istio_group() -> CaptureGroupResult:
    return _group(
        "009__capture_prometheus_metrics_istio_gateway",
        [
            _metric("istio_5xx_ratio", [_series({}, [0.99])]),
            _metric(
                "istio_requests_by_code",
                [
                    _series({"response_code": "200"}, [100.0]),
                    _series({"response_code": "500"}, [99.0]),
                ],
            ),
            _metric(
                "istio_requests_by_code_destination",
                [_series({"response_code": "500", "destination_workload": "unknown"}, [99.0])],
            ),
            _metric("kuadrant_errors_rate", [_series({}, [12.0])]),
            _metric("kuadrant_denied_rate", [_series({}, [3.0])]),
            _metric("kuadrant_shim_vm_reload_failure_rate"),  # captured, no data
            _metric("cpu_usage_by_pod", [_series({"pod": "authorino-abc"}, [9.8])]),
            _metric("praxis_extproc_streams_inflight"),  # captured, no data
        ],
    )


def test_praxis_sections_red_case():
    sections = build_praxis_status_sections([_istio_group()], None, _thresholds())
    assert len(sections) == 1
    by_id = {i.id: i for i in sections[0].indicators}

    assert by_id["istio_5xx_ratio"].status == STATUS_RED
    assert by_id["istio_5xx_ratio"].value == 0.99
    assert by_id["kuadrant_errors_rate"].status == STATUS_RED
    authorino = [i for i in sections[0].indicators if i.id == "authorino_cpu"]
    assert authorino[0].status == STATUS_RED
    assert authorino[0].value == 9.8
    assert authorino[0].scope == "authorino-abc"

    # envoy-local share of 500s: all 500s from unknown destination
    assert by_id["envoy_local_500_share"].value == 1.0


def test_praxis_sections_no_data_is_unknown():
    sections = build_praxis_status_sections([_istio_group()], None, _thresholds())
    by_id = {i.id: i for i in sections[0].indicators}
    # captured but empty series -> unknown, never a crash
    assert by_id["extproc_occupancy"].status == STATUS_UNKNOWN


def test_praxis_sections_absent_capture_returns_no_section():
    vllm = _group("000__capture_prometheus_metrics_vllm", [])
    assert build_praxis_status_sections([vllm], None, _thresholds()) == []


def _thresholds():
    from projects.caliper.postprocess.prometheus.status import resolve_thresholds

    return resolve_thresholds()


# ── composed report ───────────────────────────────────────────────────


def _write_capture_group(prom_root: Path, group_name: str, metrics: dict[str, list[dict]]) -> Path:
    capture_dir = prom_root / group_name
    prom_dir = capture_dir / "prometheus_metrics"
    profiles_dir = capture_dir / "src" / "metric_profiles"
    prom_dir.mkdir(parents=True)
    profiles_dir.mkdir(parents=True)

    for metric_name, datapoints in metrics.items():
        prom_dir.joinpath(f"{metric_name}.json").write_text(json.dumps(datapoints))

    prom_dir.joinpath("metrics_metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "variables": {},
                "results": {
                    name: {"status": "ok", "description": name, "unit": ""} for name in metrics
                },
            }
        )
    )
    profiles_dir.joinpath("profile.yaml").write_text(yaml.safe_dump([]))
    return capture_dir


def _guidellm_record(test_path: str) -> UnifiedResultRecord:
    return UnifiedResultRecord(
        test_base_path=test_path,
        distinguishing_labels={"endpoint": "maas/praxis"},
        metrics={
            "performance_curves": {
                "intended_concurrency": [256],
                "successful_requests": [384],
                "errored_requests": [8164],
            },
            "error_breakdown": [{"HTTPStatusError('500')": 8164}],
        },
        run_identity={"guidellm": True},
        parse_notes=[],
    )


def _make_model(tmp_path: Path) -> UnifiedRunModel:
    test_dir = tmp_path / "003__test" / "006__maas_praxis"
    bench_dir = test_dir / "006__benchmarking" / "000__run_guidellm_benchmark"
    bench_dir.mkdir(parents=True)
    bench_dir.joinpath("results", "benchmarks.json").parent.mkdir(exist_ok=True)
    bench_file = bench_dir / "results" / "benchmarks-rate-256-0.json"
    bench_file.parent.mkdir(parents=True, exist_ok=True)
    bench_file.write_text(
        json.dumps(
            {
                "benchmarks": [
                    {
                        "config": {"strategy": {"streams": 256}},
                        "start_time": 100.0,
                        "end_time": 200.0,
                    }
                ]
            }
        )
    )

    _write_capture_group(
        test_dir / "007__prometheus_metrics",
        "009__capture_prometheus_metrics_istio_gateway",
        {"istio_5xx_ratio": [{"timestamp": "2026-01-01T00:01:00Z", "labels": {}, "value": 0.99}]},
    )
    _write_capture_group(
        test_dir / "007__prometheus_metrics",
        "008__capture_prometheus_metrics_worker_node",
        {
            "worker_cpu_usage_per_node": [
                {"timestamp": "2026-01-01T00:01:00Z", "labels": {"node": "w1"}, "value": 15.0}
            ],
            "worker_cpu_capacity_per_node": [
                {"timestamp": "2026-01-01T00:01:00Z", "labels": {"node": "w1"}, "value": 16.0}
            ],
        },
    )

    node = BaseTestNode(
        directory=test_dir,
        test_labels={},
        test_path=Path("003__test/006__maas_praxis"),
        artifact_paths=sorted(test_dir.rglob("*")),
    )
    record = _guidellm_record("003__test/006__maas_praxis")
    return UnifiedRunModel(
        plugin_module="projects.ag_praxis.postprocess.ag_praxis.plugin",
        base_directory=str(tmp_path),
        test_nodes=[node],
        unified_result_records=[record],
    )


def test_generate_composed_test_status_report(tmp_path: Path):
    model = _make_model(tmp_path)
    report_path = generate_composed_test_status_report(model, tmp_path / "out")

    assert report_path is not None
    html = report_path.read_text()
    assert "RED" in html
    # guidellm section
    assert "95.5%" in html
    # generic prometheus section, prefixed with the endpoint
    assert "maas/praxis — Worker nodes" in html
    # praxis section
    assert "maas/praxis — Praxis gateway path" in html


def test_generate_composed_report_no_guidellm_records(tmp_path: Path):
    model = UnifiedRunModel(
        plugin_module="p",
        base_directory=str(tmp_path),
        test_nodes=[],
        unified_result_records=[],
    )
    assert generate_composed_test_status_report(model, tmp_path / "out") is None


def test_unknown_threshold_key_raises(tmp_path: Path):
    model = _make_model(tmp_path)
    with pytest.raises(ValueError, match="error_rate_redd"):
        generate_composed_test_status_report(
            model, tmp_path / "out", {"test_status_thresholds": {"error_rate_redd": 0.5}}
        )


def test_null_thresholds_resolve_to_plugin_preferred():
    # The project config declares every key as null: null means "use the
    # preferred value", not "disable the red flag".
    all_null = dict.fromkeys(PRAXIS_STATUS_THRESHOLDS)
    resolved = resolve_praxis_thresholds(all_null)
    assert resolved == PRAXIS_STATUS_THRESHOLDS


def test_non_null_threshold_overrides_plugin_preferred():
    resolved = resolve_praxis_thresholds({"error_rate_red": 0.5, "authorino_cpu_red": None})
    assert resolved["error_rate_red"] == 0.5
    # null does not override — the preferred value stays in force
    assert resolved["authorino_cpu_red"] == PRAXIS_STATUS_THRESHOLDS["authorino_cpu_red"]


def test_project_config_thresholds_are_all_null():
    config_path = Path(__file__).parent.parent / "orchestration" / "config.d" / "caliper.yaml"
    config = yaml.safe_load(config_path.read_text())
    thresholds = config["postprocess"]["visualize"]["plugin_settings"]["test_status_thresholds"]

    assert set(thresholds) == set(PRAXIS_STATUS_THRESHOLDS)
    assert all(value is None for value in thresholds.values())


def test_plugin_intercept_generates_single_report(tmp_path: Path):
    model = _make_model(tmp_path)
    plugin = AgPraxisPlugin()
    reports = plugin.visualize(
        model,
        tmp_path / "out",
        ["report_test_status"],
        None,
        None,
        plugin_settings={"legend_keys": ["endpoint"]},
    )

    assert len(reports) == 1
    report = reports[0]
    assert report.source == "guidellm"
    assert report.scope == "global"
    assert report.title == "Test Status Report"
    assert (tmp_path / "out" / report.path).exists()
