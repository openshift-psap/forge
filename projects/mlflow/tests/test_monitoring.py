import csv
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from io import StringIO
from math import inf
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.cluster.library.prom import metrics
from projects.mlflow.orchestration import test_phase
from projects.mlflow.postprocess.plugin import ReplayPlugin
from projects.mlflow.postprocess.resources import read_samples
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.run_k6_workload import histogram, main


def test_server_and_monitors(tmp_path, monkeypatch):
    container = {
        "name": "mlflow",
        "image": "nightly",
        "imageID": "sha256:123",
        "ready": True,
        "containerID": "containerd://123",
    }
    pod = {"metadata": {"name": "mlflow-a"}, "status": {"containerStatuses": [container]}}
    monkeypatch.setattr(
        main,
        "oc_get_json",
        Mock(
            side_effect=[
                {"items": [pod, pod]},
                {"metadata": {"uid": "abc"}},
            ]
        ),
    )
    apply = Mock()
    monkeypatch.setattr(main, "oc_apply", apply)
    main.record_server(
        SimpleNamespace(namespace="bench", artifact_dir=tmp_path, monitoring=True),
        SimpleNamespace(
            applications="opendatahub",
            backend=backend_for_mode("standalone", "bench"),
        ),
    )
    assert json.loads((tmp_path / "server.json").read_text()) == {
        "image": "nightly",
        "image_id": "sha256:123",
    }
    pg, server = [call.args[1] for call in apply.call_args_list]
    assert pg["metadata"]["namespace"] == "bench"
    assert server["metadata"]["namespace"] == "opendatahub"
    assert server["metadata"]["ownerReferences"][0]["uid"] == "abc"


def test_missing_baseline_warns_and_keeps_workload_running(monkeypatch):
    ctx = SimpleNamespace(_baseline_deadline=300, _histogram_source=None)
    monkeypatch.setattr(main, "monotonic", Mock(side_effect=[10, 300]))
    monkeypatch.setattr(main, "_read_histogram", Mock(side_effect=TimeoutError))
    warning = Mock()
    monkeypatch.setattr(main.user_notification, "warning", warning)
    args = SimpleNamespace(monitoring=True, agents=1024)
    assert main.wait_for_prometheus_baseline(args, ctx)[0] is False
    assert "omitted" in main.wait_for_prometheus_baseline(args, ctx)
    assert "No Prometheus baseline" in main.capture_replay_latency(args, ctx)
    warning.assert_called_once()


def test_replay_histogram_subtracts_baseline_per_target():
    first = {
        ("mlflow-a", "a"): {0.25: 90, 0.5: 100, inf: 100},
        ("mlflow-b", "b"): {0.25: 0, 0.5: 10, inf: 10},
    }
    last = {
        ("mlflow-a", "a"): {0.25: 90, 0.5: 170, inf: 170},
        ("mlflow-b", "b"): {0.25: 20, 0.5: 40, inf: 40},
    }
    assert histogram.percentiles(first, last) == {
        "mlflow_otlp_replay_p50_ms": 343.75,
        "mlflow_otlp_replay_p95_ms": 484.375,
        "mlflow_otlp_replay_p99_ms": 496.875,
    }
    del last[("mlflow-b", "b")]
    with pytest.raises(ValueError, match="targets changed"):
        histogram.percentiles(first, last)


def test_histogram_selects_the_scrapes_on_either_side_of_replay(monkeypatch):
    source = histogram.HistogramSource.__new__(histogram.HistogramSource)
    source.host, source.tls, source.token, source.query = "example.test", None, "test", "buckets"
    buckets = [
        {
            "metric": {"pod": "mlflow-a", "instance": "a", "le": bound},
            "values": [[90, "0"], [100, "5"], [106, "10"], [115, "20"]],
        }
        for bound in ("0.5", "+Inf")
    ]
    payload = {"status": "success", "data": {"resultType": "matrix", "result": buckets}}
    connection = Mock()
    monkeypatch.setattr(histogram.http.client, "HTTPSConnection", Mock(return_value=connection))
    monkeypatch.setattr(histogram, "monotonic", lambda: 0)
    connection.getresponse.side_effect = [
        SimpleNamespace(status=200, read=StringIO(json.dumps(payload)).read) for _ in range(2)
    ]
    assert source.snapshot(101, 5) == {("mlflow-a", "a"): {0.5: 5, inf: 5}}
    assert source.snapshot(105, 5, after=True) == {("mlflow-a", "a"): {0.5: 10, inf: 10}}


def test_capture_and_report(tmp_path, monkeypatch):
    work = tmp_path / "003__run_k6_workload"
    work.mkdir()
    (work / "replay-start.txt").write_text("2026-01-01T12:00:00.300Z")
    (work / "replay-end.txt").write_text("2026-01-01T12:01:30.300Z")
    capture = Mock()
    monkeypatch.setattr(
        test_phase,
        "env",
        SimpleNamespace(ARTIFACT_DIR=tmp_path, NextArtifactDir=lambda _: nullcontext()),
    )
    monkeypatch.setattr(test_phase, "capture_prometheus", capture)
    test_phase.capture_replay(SimpleNamespace(namespace="bench", mode="standalone"))
    start, end, params = capture.call_args.args
    assert start == datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)
    assert end == datetime(2026, 1, 1, 12, 1, 30, tzinfo=UTC)
    project = Path(__file__).parents[1] / "orchestration"
    config = yaml.safe_load((project / "config.d/prom.yaml").read_text())["capture"]
    assert config["db"]["system_metrics"]["enabled"] and config["db"]["user_workload"]["enabled"]
    group = config["metrics"]["groups"]["replay"]
    assert metrics.interpolate_variables(group["variables"], params) == {
        "NAMESPACE": "bench",
        "MLFLOW_NAMESPACE": "opendatahub",
    }
    profile = metrics.load_profile_metadata(project / "metrics/replay.yaml")
    profile_source = (project / "metrics/replay.yaml").read_text()
    assert "rate(mlflow_spans_ingested_total{" in profile_source
    assert "rate(mlflow_otlp_request_duration_seconds_count{" in profile_source
    assert "rate(mlflow_trace_ingestion_server_errors_total{" in profile_source
    assert "histogram_quantile(0.50" in profile_source
    assert "histogram_quantile(0.95" in profile_source
    assert "histogram_quantile(0.99" in profile_source
    dest = tmp_path / "004__capture_prometheus_metrics_replay/prometheus_metrics"
    dest.mkdir(parents=True)
    profiles = dest.parent / "src/metric_profiles"
    profiles.mkdir(parents=True)
    (profiles / "replay.yaml").write_text(profile_source)
    for entry in profile:
        if entry.metric_name == "pg_active":
            continue
        points = [
            {"timestamp": timestamp, "value": value}
            for timestamp, value in [
                ("2026-01-01T12:00:00Z", 99),
                ("2026-01-01T12:00:16Z", 2),
                ("2026-01-01T12:01:16Z", 4),
                ("2026-01-01T12:01:45Z", 100),
            ]
        ]
        (dest / f"{entry.metric_name}.json").write_text(json.dumps(points))
    metrics.build_metadata_index(profile, dest)
    (work / "server.json").write_text(json.dumps({"image": "nightly", "image_id": "sha256:123"}))
    (work / "metrics.json").write_text(
        json.dumps(
            {
                "elapsed_seconds": 90,
                "total_exported_spans_per_second": 60,
                "delivery_percent": 100,
                "mlflow_otlp_replay_p50_ms": 4,
                "mlflow_otlp_replay_p95_ms": 8,
                "mlflow_otlp_replay_p99_ms": 9,
            }
        )
    )
    (work / "collector.jsonl").write_text(
        json.dumps(
            {
                "seconds": 5,
                "received_spans_per_second": 72,
                "exported_spans_per_second": 60,
                "queue": 1,
            }
        )
    )
    node = SimpleNamespace(
        artifact_paths=list(tmp_path.rglob("*")), test_labels={"agents": 4}, test_path=tmp_path
    )
    plugin = ReplayPlugin()
    records = plugin.parse([node]).records
    result = records[0].metrics
    assert result["mlflow_otlp_replay_p50_ms"] == 4
    assert result["mlflow_otlp_replay_p95_ms"] == 8
    assert result["mlflow_otlp_replay_p99_ms"] == 9
    assert result["mlflow_cpu_mean"] == 4
    assert result["mlflow_memory_peak"] == 4
    assert result["spans_per_cpu_second"] == 15
    assert "pg_active_peak" not in result
    model = SimpleNamespace(unified_result_records=records)
    kpis, _ = plugin.compute_kpis(model)
    kpi_ids = {kpi.kpi_id for kpi in kpis}
    assert "pg_cpu_mean" in kpi_ids
    assert {"mlflow_otlp_replay_p50_ms", "mlflow_otlp_replay_p95_ms"} <= kpi_ids
    assert "mlflow_otlp_replay_p99_ms" not in kpi_ids
    reports = plugin.visualize(model, tmp_path)
    for report in reports:
        page = (tmp_path / report.path).read_text()
        assert page.count("new ResizeObserver") == 1
        assert page.index("new ResizeObserver") > page.rfind("Plotly.newPlot")
    path = tmp_path / reports[0].path
    html = path.with_name(f"{path.stem}_performance.html").read_text()
    assert "Replay performance" in html and "sha256:123" in html
    resources = path.with_name(f"{path.stem}_resources.html").read_text()
    assert all(f"OTLP replay p{q}" in resources for q in (50, 95, 99))
    assert "OTLP request p95" in html and 'class="plot-card' in html
    assert '<script src="https://cdn.plot.ly/plotly-latest.min.js"></script>' in html
    otlp_report = path.with_name(f"{path.stem}_otlp_internal.html")
    assert otlp_report.is_file()
    otlp_html = otlp_report.read_text()
    assert "MLflow OTLP internals" in otlp_html
    assert "Successfully ingested spans" in otlp_html
    assert "Raw request payload · p95 MiB" in otlp_html
    assert "Spans per request · p99" in otlp_html
    row = next(csv.DictReader(path.with_name("matrix.csv").read_text().splitlines()))
    assert "samples" not in row and float(row["pg_cpu_mean"]) == 4


def test_scaling_and_diagnostic_labels_follow_agent_count(tmp_path):
    records = []
    for agents, revision in [(64, "first"), (128, "first"), (256, "second")]:
        records.append(
            SimpleNamespace(
                distinguishing_labels={
                    "agents": agents,
                    "workers": 8,
                    "replicas": 1,
                    "dataset_revision": revision,
                    "expected_spans": agents * 10,
                },
                metrics={
                    "total_exported_spans_per_second": agents / 2,
                    "postgresql_diagnostics": [
                        {"name": "pg_stat_statements.txt", "content": "SELECT a < b"}
                    ],
                },
            )
        )
    plugin = ReplayPlugin()
    model = SimpleNamespace(unified_result_records=records)
    reports = plugin.visualize(model, tmp_path)
    overview = (tmp_path / reports[0].path).read_text()
    scaling = overview.split('id="agent-scaling"')[1]
    assert "Measured export throughput" in scaling
    assert '"x":[64,128]' in scaling
    pg = next(tmp_path / r.path for r in reports if r.path.endswith("_postgresql.html"))
    diagnostics = pg.read_text().split('id="pg-query-diagnostics"')[1]
    assert "<summary>agents=64 · dataset_revision=first <span>" in diagnostics
    assert "<summary>Run configuration</summary>" in diagnostics
    assert "<dt>expected_spans</dt><dd>640</dd>" in diagnostics
    assert '<pre class="pg-aligned">SELECT a &lt; b</pre>' in diagnostics


def test_per_replica_resources_and_cluster_page(tmp_path):
    project = Path(__file__).parents[1] / "orchestration"
    config = yaml.safe_load((project / "config.d/prom.yaml").read_text())
    assert config["capture"]["metrics"]["groups"]["cluster"] == {"files": ["cluster"]}
    assert config["capture"]["metrics"]["groups"]["network"] == {"files": ["network"]}
    assert config["capture"]["metrics"]["groups"]["storage"] == {
        "files": ["storage"],
        "variables": {"NAMESPACE": "{namespace}"},
    }
    cluster_profile = metrics.load_profile_metadata(project / "metrics/cluster.yaml")
    network_profile = metrics.load_profile_metadata(project / "metrics/network.yaml")
    storage_profile = metrics.load_profile_metadata(project / "metrics/storage.yaml")
    assert {entry.metric_name for entry in network_profile} >= {
        "node_network_receive_mib",
        "pod_network_receive_mib",
        "pod_network_transmit_mib",
    }
    assert {entry.metric_name for entry in storage_profile} >= {
        "node_disk_read_mib",
        "pvc_utilization_percent",
        "pod_fs_write_mib",
    }
    assert {entry.metric_name for entry in cluster_profile} == {
        "node_cpu_usage",
        "node_cpu_utilization",
        "node_memory_usage",
        "node_memory_utilization",
        "node_pod_cpu",
    }

    work = tmp_path / "003__run_k6_workload"
    work.mkdir()
    (work / "replay-start.txt").write_text("2026-01-01T12:00:00Z")
    capture = tmp_path / "004__capture_prometheus_metrics_cluster"
    prom_dir = capture / "prometheus_metrics"
    profiles_dir = capture / "src/metric_profiles"
    prom_dir.mkdir(parents=True)
    profiles_dir.mkdir(parents=True)

    profile = [
        {
            "metricName": name,
            "description": name.replace("_", " "),
            "unit": unit,
            "query": f"{name}[1m]",
            "legendLabels": labels,
        }
        for name, unit, labels in [
            ("k6_cpu_by_pod", "cores", ["pod"]),
            ("otel_collector_cpu_by_pod", "cores", ["pod"]),
            ("node_cpu_usage", "cores", ["node"]),
            ("node_cpu_utilization", "%", ["node"]),
            ("node_memory_usage", "GiB", ["node"]),
            ("node_memory_utilization", "%", ["node"]),
            ("node_pod_cpu", "cores", ["node", "namespace", "pod"]),
        ]
    ]
    profile_path = profiles_dir / "cluster.yaml"
    profile_path.write_text(yaml.safe_dump(profile, sort_keys=False))
    series = {
        "k6_cpu_by_pod": [
            ({"pod": "k6-a"}, [1.0, 1.5]),
            ({"pod": "k6-b"}, [2.0, 2.5]),
        ],
        "otel_collector_cpu_by_pod": [
            ({"pod": "collector-a"}, [0.5, 0.7]),
            ({"pod": "collector-b"}, [0.6, 0.8]),
        ],
        "node_cpu_usage": [
            ({"node": "worker-a"}, [4.0, 5.0]),
            ({"node": "worker-b"}, [8.0, 9.0]),
        ],
        "node_cpu_utilization": [
            ({"node": "worker-a"}, [25.0, 30.0]),
            ({"node": "worker-b"}, [50.0, 55.0]),
        ],
        "node_memory_usage": [
            ({"node": "worker-a"}, [16.0, 17.0]),
            ({"node": "worker-b"}, [32.0, 33.0]),
        ],
        "node_memory_utilization": [
            ({"node": "worker-a"}, [40.0, 42.0]),
            ({"node": "worker-b"}, [60.0, 62.0]),
        ],
        "node_pod_cpu": [
            ({"node": "worker-a", "namespace": "bench", "pod": "pod-a"}, [0.5, 0.6]),
            ({"node": "worker-a", "namespace": "bench", "pod": "pod-b"}, [0.25, 0.3]),
            ({"node": "worker-b", "namespace": "bench", "pod": "pod-c"}, [1.0, 1.1]),
        ],
    }
    for entry in profile:
        points = []
        for labels, values in series[entry["metricName"]]:
            points.extend(
                {"timestamp": f"2026-01-01T12:01:{second:02d}Z", "value": value, "labels": labels}
                for second, value in zip((0, 15), values, strict=True)
            )
        (prom_dir / f"{entry['metricName']}.json").write_text(json.dumps(points))
    metrics.build_metadata_index(metrics.load_profile_metadata(profile_path), prom_dir)

    captured_metrics = {"elapsed_seconds": 120, "total_exported_spans_per_second": 10}
    samples = read_samples(
        work,
        list(tmp_path.rglob("*")),
        captured_metrics,
        {},
    )
    assert {entry["labels"]["pod"] for entry in samples["__series__"]["k6_cpu_by_pod"]} == {
        "k6-a",
        "k6-b",
    }
    assert len(samples["__series__"]["otel_collector_cpu_by_pod"]) == 2

    record = SimpleNamespace(
        distinguishing_labels={"agents": 4, "workers": 8, "replicas": 2},
        metrics={**captured_metrics, "samples": samples, "postgresql_diagnostics": []},
    )
    reports = ReplayPlugin().visualize(
        SimpleNamespace(unified_result_records=[record]), tmp_path / "report"
    )
    resources = next(
        tmp_path / "report" / report.path
        for report in reports
        if report.path.endswith("_resources.html")
    ).read_text()
    assert all(pod in resources for pod in ("k6-a", "k6-b", "collector-a", "collector-b"))

    cluster = next(
        tmp_path / "report" / report.path
        for report in reports
        if report.path.endswith("_cluster_resources.html")
    ).read_text()
    assert "Node resources" in cluster
    assert "Per-node pod CPU" in cluster
    assert all(node in cluster for node in ("worker-a", "worker-b"))
    assert all(pod in cluster for pod in ("pod-a", "pod-b", "pod-c"))


def test_network_storage_pages_share_run_filter(tmp_path):
    records = []
    for index, (agents, ref) in enumerate([(64, "first"), (128, "second")]):
        samples = {
            "__series__": {
                "node_network_receive_mib": [
                    {
                        "labels": {"node": "worker-a"},
                        "points": [(60, 1 + index), (75, 2 + index)],
                    }
                ],
                "pod_network_receive_mib": [
                    {
                        "labels": {
                            "node": "worker-a",
                            "namespace": "bench",
                            "pod": f"pod-{index}",
                        },
                        "points": [(60, 0.1), (75, 0.2)],
                    }
                ],
                "node_disk_read_mib": [
                    {
                        "labels": {"node": "worker-a"},
                        "points": [(60, 3 + index), (75, 4 + index)],
                    }
                ],
                "pvc_used_gib": [
                    {
                        "labels": {
                            "namespace": "bench",
                            "persistentvolumeclaim": "postgresql",
                        },
                        "points": [(60, 10), (75, 11)],
                    }
                ],
                "pod_fs_read_mib": [
                    {
                        "labels": {
                            "node": "worker-a",
                            "namespace": "bench",
                            "pod": f"pod-{index}",
                        },
                        "points": [(60, 0.3), (75, 0.4)],
                    }
                ],
                "node_pod_cpu": [
                    {
                        "labels": {
                            "node": "worker-a",
                            "namespace": "bench",
                            "pod": f"pod-{index}",
                        },
                        "points": [(60, 0.5), (75, 0.6)],
                    }
                ],
            }
        }
        records.append(
            SimpleNamespace(
                distinguishing_labels={
                    "agents": agents,
                    "workers": 3,
                    "replicas": 1,
                    "upstream_ref": ref,
                },
                metrics={
                    "elapsed_seconds": 120,
                    "total_exported_spans_per_second": 10 + index,
                    "samples": samples,
                    "postgresql_diagnostics": [],
                },
            )
        )

    reports = ReplayPlugin().visualize(SimpleNamespace(unified_result_records=records), tmp_path)
    pages = {}
    for suffix in ("_cluster_resources.html", "_networking.html", "_storage.html"):
        report = next(report for report in reports if report.path.endswith(suffix))
        pages[suffix] = (tmp_path / report.path).read_text()
        assert "data-run-filter" in pages[suffix]
        assert "All runs" in pages[suffix]
        assert "Run 1" in pages[suffix] and "Run 2" in pages[suffix]
        assert "data-run-card" in pages[suffix]
        assert "Plotly.restyle" in pages[suffix]
        assert '"meta":{"run":0}' in pages[suffix]
        assert '"meta":{"run":1}' in pages[suffix]

    assert "Node network" in pages["_networking.html"]
    assert "Per-node pod network receive" in pages["_networking.html"]
    assert "pod-0" in pages["_networking.html"]
    assert "pod-1" in pages["_networking.html"]
    assert "Storage metrics" in pages["_storage.html"]
    assert "Per-node pod filesystem reads" in pages["_storage.html"]
    assert "postgresql" in pages["_storage.html"]
    assert "Per-node pod CPU" in pages["_cluster_resources.html"]

    resources = next(
        tmp_path / report.path for report in reports if report.path.endswith("_resources.html")
    ).read_text()
    assert "data-run-filter" not in resources
