import csv
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from projects.cluster.library.prom import metrics
from projects.mlflow.orchestration import test_phase
from projects.mlflow.postprocess.plugin import ReplayPlugin
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.run_k6_workload import main


def test_server_and_monitors(tmp_path, monkeypatch):
    container = {"name": "mlflow", "image": "nightly", "imageID": "sha256:123", "ready": True}
    pod = {"metadata": {}, "status": {"containerStatuses": [container]}}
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


def test_capture_and_report(tmp_path, monkeypatch):
    work = tmp_path / "003__run_k6_workload"
    work.mkdir()
    (work / "replay-start.txt").write_text("2026-01-01T12:00:00.300Z")
    (work / "metrics.json").write_text(json.dumps({"elapsed_seconds": 30}))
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
    assert end == datetime(2026, 1, 1, 12, 0, 30, tzinfo=UTC)
    project = Path(__file__).parents[1] / "orchestration"
    config = yaml.safe_load((project / "config.d/prom.yaml").read_text())["capture"]
    assert config["db"]["system_metrics"]["enabled"] and config["db"]["user_workload"]["enabled"]
    group = config["metrics"]["groups"]["replay"]
    assert metrics.interpolate_variables(group["variables"], params) == {
        "NAMESPACE": "bench",
        "MLFLOW_NAMESPACE": "opendatahub",
        "REPLAY_SECONDS": "29",
        "REPLAY_END": str(int(end.timestamp())),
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
    for entry in profile:
        if entry.metric_name == "pg_active":
            continue
        points = [
            {"timestamp": f"2026-01-01T12:00:{sec:02d}Z", "value": value}
            for sec, value in [(0, 99), (1, 2), (16, 4), (45, 100)]
        ]
        (dest / f"{entry.metric_name}.json").write_text(json.dumps(points))
    metrics.build_metadata_index(profile, dest)
    (work / "server.json").write_text(json.dumps({"image": "nightly", "image_id": "sha256:123"}))
    (work / "metrics.json").write_text(
        json.dumps(
            {"elapsed_seconds": 30, "otel_exported_spans_per_second": 60, "delivery_percent": 100}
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
    for quantile in (50, 95, 99):
        assert result[f"mlflow_otlp_replay_p{quantile}_ms"] == 4
    assert result["mlflow_cpu_mean"] == 3
    assert result["mlflow_memory_peak"] == 4
    assert result["spans_per_cpu_second"] == 20
    assert "pg_active_peak" not in result
    reports = plugin.visualize(SimpleNamespace(unified_result_records=records), tmp_path)
    for report in reports:
        page = (tmp_path / report.path).read_text()
        assert page.count("new ResizeObserver") == 1
        assert page.index("new ResizeObserver") > page.rfind("Plotly.newPlot")
    path = tmp_path / reports[0].path
    html = path.with_name(f"{path.stem}_performance.html").read_text()
    assert "Replay performance" in html and "sha256:123" in html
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
    assert "samples" not in row and float(row["pg_cpu_mean"]) == 3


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
                    "otel_exported_spans_per_second": agents / 2,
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
