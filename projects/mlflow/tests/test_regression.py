"""Exercise replay artifacts through Caliper's public KPI and analysis paths."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import yaml

from projects.caliper.engine.kpi.analyze import Verdict, run_kpi_analysis
from projects.caliper.engine.kpi.format import transform_kpis_to_hierarchical_format
from projects.caliper.engine.kpi.html_generator import generate_regression_html_from_file
from projects.mlflow.postprocess import plugin


def test_replay_counters_and_postgres(tmp_path):
    work = tmp_path / "003__run_k6_workload"
    work.mkdir()
    start = datetime(2026, 1, 1, tzinfo=UTC)
    (work / "replay-start.txt").write_text(start.isoformat())
    (work / "metrics.json").write_text(
        json.dumps(dict(otel_exported_spans=1000, otel_collector_replicas=2))
    )
    (work / "k6-summary.json").write_text(
        json.dumps(
            {
                "agent_start_unix_ms": {"values": {"max": (start.timestamp() + 60) * 1000}},
                "agent_finish_unix_ms": {"values": {"max": (start.timestamp() + 90) * 1000}},
            }
        )
    )
    (work / "collector.jsonl").write_text(
        "\n".join(
            json.dumps(
                dict(
                    seconds=t,
                    sent=sent,
                    queue=i * 10,
                    received_spans_per_second=1,
                    exported_spans_per_second=1,
                )
            )
            for i, (t, sent) in enumerate([(10, 10), (60, 200), (65, 300), (90, 500), (100, 1000)])
        )
    )
    config = {
        "processors": {"batch": {"send_batch_max_size": 5, "timeout": "1s"}},
        "exporters": {"otlphttp": {"sending_queue": {"num_consumers": 24, "queue_size": 100}}},
    }
    (tmp_path / "collector-collector-ConfigMap.yaml").write_text(
        yaml.safe_dump({"data": {"config.yaml": yaml.safe_dump(config)}})
    )
    pg = work / "postgresql_stats"
    pg.mkdir()
    (pg / "pg_live_locks.jsonl").write_text('{"waits":[]}\n{"waits":[{},{}]}\n')
    (pg / "pg_stat_statements_detail.csv").write_text(
        'total_exec_time,query\n300,"a,b"\n200,"two\nlines"\n'
    )
    node = SimpleNamespace(
        artifact_paths=list(tmp_path.rglob("*")), test_labels={"agents": "128"}, test_path=tmp_path
    )
    record = plugin.ReplayPlugin().parse([node]).records[0]
    assert record.metrics["spans_per_second"] == 10
    assert record.metrics["otel_queue_utilization_p95"] == 20
    assert record.metrics["pg_lock_contention_percent"] == 50
    assert record.metrics["pg_sql_ms_per_span"] == 0.5
    assert record.distinguishing_labels["collector_consumers"] == "24"
    assert record.distinguishing_labels["collector_batch_timeout"] == "1s"
    kpis, _ = plugin.ReplayPlugin().compute_kpis(SimpleNamespace(unified_result_records=[record]))
    assert kpis
    assert {kpi.timestamp for kpi in kpis} == {start.isoformat()}


@pytest.mark.parametrize("mode", ["upstream", "midstream"])
def test_regression_matches_only_equivalent_cells(tmp_path, mode):
    def write_run(path, version, day, values, workers="8"):
        records = []
        for agents, value in values.items():
            labels = dict(
                mode=mode, agents=str(agents), replicas="1", workers=workers, source="exgentic"
            )
            if mode == "upstream":
                labels.update(image_id="same-runtime", upstream_ref=version)
            else:
                labels.update(image_id=version)
            metrics = dict.fromkeys(plugin.KPIS, value)
            metrics["delivery_percent"] = 100 if version != "current" else 94
            metrics["otel_drain_seconds"] = 0 if version != "current" else 2
            metrics["pg_lock_contention_percent"] = 0 if version != "current" else 9
            records.append(
                SimpleNamespace(
                    test_base_path=f"{version}-{agents}",
                    distinguishing_labels=labels,
                    metrics=metrics,
                )
            )
        model = SimpleNamespace(unified_result_records=records, plugin_module=plugin.__name__)
        kpis, _ = plugin.ReplayPlugin().compute_kpis(model)
        for item in kpis:
            item.timestamp = f"2026-01-{day:02d}T00:00:00Z"
        result = transform_kpis_to_hierarchical_format([k.to_dict() for k in kpis], model)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result.to_dict()))

    history = tmp_path / "history"
    current = tmp_path / "kpis.json"
    write_run(current, "current", 10, {128: 10, 256: 200, 512: 100})
    output = tmp_path / "report.json"
    write_run(history / "1" / "kpis.json", "1", 1, {128: 10, 256: 100})
    _, first_report = run_kpi_analysis(current, history, output, plugin.__name__)
    first = {(r.labels.distinct_keys["agents"], r.kpi_id): r for r in first_report.results}
    for key in plugin.REGRESSION_THRESHOLDS:
        assert first["128", key].baseline_count == 1
        assert first["128", key].verdict in (Verdict.PASS, Verdict.REGRESSION)
        assert first["512", key].verdict == Verdict.NO_BASELINE
    assert first["256", "mlflow_memory_peak"].verdict == Verdict.REGRESSION

    for day in range(2, 7):
        values = {128: 10 if day < 6 else 500, 256: 100}
        write_run(history / str(day) / "kpis.json", str(day), day, values)
    write_run(history / "duplicate" / "kpis.json", "5", 1, {128: 999})
    write_run(history / "same" / "kpis.json", "current", 7, {128: 999})
    write_run(history / "other" / "kpis.json", "other", 8, {128: 999, 512: 999}, workers="4")
    status, report = run_kpi_analysis(current, history, output, plugin.__name__)
    assert status.regressions_detected
    assert len(report.results) == 21
    results = {(r.labels.distinct_keys["agents"], r.kpi_id): r for r in report.results}
    assert len(results) == 21
    for key in plugin.REGRESSION_THRESHOLDS:
        small = results["128", key]
        assert small.baseline_count == 5
        assert all(b["value"] != 999 for b in small.baseline_values)
        version_key = "upstream_ref" if mode == "upstream" else "image_id"
        assert [b["comparison_keys"][version_key] for b in small.baseline_values] == [
            "6",
            "5",
            "4",
            "3",
            "2",
        ]
        assert results["512", key].verdict == Verdict.NO_BASELINE
    assert results["128", "mlflow_memory_peak"].details["baseline_median"] == 10
    assert results["128", "mlflow_memory_peak"].verdict == Verdict.PASS
    assert results["256", "mlflow_memory_peak"].verdict == Verdict.REGRESSION
    assert results["256", "spans_per_second"].verdict == Verdict.PASS
    assert results["128", "delivery_percent"].verdict == Verdict.REGRESSION
    assert results["128", "pg_lock_waiters_mean"].verdict == Verdict.PASS
    assert results["256", "pg_lock_waiters_mean"].verdict == Verdict.REGRESSION
    assert results["256", "mlflow_otlp_replay_p50_ms"].verdict == Verdict.REGRESSION
    assert results["256", "mlflow_otlp_replay_p95_ms"].verdict == Verdict.REGRESSION
    assert results["256", "mlflow_cpu_peak"].verdict == Verdict.REGRESSION
    html = generate_regression_html_from_file(output).read_text()
    assert "agents=128" in html and "agents=256" in html
    assert "-6 pp" in html
