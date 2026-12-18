import csv
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.mlflow.orchestration import test_phase
from projects.mlflow.postprocess.plugin import ReplayPlugin
from projects.mlflow.toolbox.run_k6_workload import dataset, main, metrics


def test_exact_selection():
    with dataset.SELECTION.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len({r["session"] for r in rows}) == 28
    assert all(int(r["failed_chat_spans"]) == 0 for r in rows)
    assert sum(int(r["spans"]) for r in rows) == 3620


def test_recorded_root_and_parent_order():
    span = dict(
        name="chat",
        kind="SPAN_KIND_CLIENT",
        status={"code": 1, "message": None},
        start_time="2026-01-01T00:00:00Z",
        end_time="2026-01-01T00:00:02Z",
        events="[]",
        attributes={},
        resource_attributes={"service.name": "agent"},
    )
    root = dict(span, span_id="a", parent_span_id=None)
    child = dict(span, span_id="b", parent_span_id="a", end_time="2026-01-01T00:00:01Z")
    row = dict(benchmark="swebench", session_id="example", harness="solo", spans=[root, child])
    expected = dict(harness="solo", spans="2", duration_s="2")
    spans = dataset.encode_session(row, expected)
    assert [(s["parent"], s["end"]) for s in spans] == [(1, 1000), (None, 2000)]
    with pytest.raises(ValueError, match="differs"):
        dataset.encode_session(row, dict(expected, spans="3"))


def test_collector_counter_deltas():
    first = metrics.parse_metrics(
        "otelcol_exporter_sent_spans 3\notelcol_receiver_accepted_spans 3"
    )
    last = metrics.parse_metrics(
        'otelcol_receiver_accepted_spans_total{receiver="otlp"} 13\n'
        'otelcol_exporter_sent_spans{exporter="otlphttp"} 11\notelcol_exporter_queue_size 1'
    )
    first.update(time=1, pod="one", restarts=0)
    last.update(time=6, pod="one", restarts=0)
    point = metrics.delta(first, last)
    assert (point["accepted"], point["sent"], point["queue"], point["seconds"]) == (10, 8, 1, 5)
    with pytest.raises(RuntimeError, match="restarted"):
        metrics.delta(first, dict(last, restarts=1))
    with pytest.raises(RuntimeError, match="reset"):
        metrics.delta(last, first)


def test_delivery_and_caliper(monkeypatch, tmp_path):
    directory = tmp_path / "001__run_k6_workload"
    directory.mkdir()
    args = SimpleNamespace(artifact_dir=directory, agents=1)
    k6 = {
        k: {"values": v}
        for k, v in {
            "spans_sent": {"count": 10, "rate": 3},
            "batches": {"count": 2, "rate": 0.6},
            "iterations": {"count": 1},
            "span_errors": {"count": 0},
            "spans_per_batch": {"avg": 5, "p(95)": 6},
            "batch_latency_ms": {"p(95)": 15},
            "replay_lag_ms": {"p(95)": 2},
        }.items()
    }
    ctx = SimpleNamespace(k6=k6, expected=10, peak_queue=1)
    point = dict(seconds=5, queue=1, accepted=10, sent=8, failed=0, refused=0, enqueue_failed=0)
    monkeypatch.setattr(main, "sample", lambda *_: point)
    assert main.finalize_metrics(args, ctx)[0] is False
    point.update(queue=0, failed=2)
    with pytest.raises(RuntimeError, match="mismatch"):
        main.finalize_metrics(args, ctx)
    path = directory / "metrics.json"
    assert json.loads(path.read_text())["delivery_percent"] == 80
    point.update(sent=10, failed=0)
    main.finalize_metrics(args, ctx)
    plugin = ReplayPlugin()
    node = SimpleNamespace(
        artifact_paths=[path],
        test_path=tmp_path,
        test_labels={
            "labels": {"agents": "1", "workers": "4", "replicas": "1", "mode": "standalone"}
        },
    )
    records = plugin.parse([node]).records
    model = SimpleNamespace(unified_result_records=records)
    assert records[0].metrics["otel_exported_spans_per_second"] == 2
    assert records[0].metrics["k6_spans_per_second"] == 3
    assert plugin.compute_kpis(model)[0]
    report = plugin.visualize(model, tmp_path)[0]
    assert (tmp_path / report.path).is_file()
    assert (tmp_path / report.path).with_name("matrix.csv").is_file()


def test_matrix(monkeypatch):
    combos = Mock()
    monkeypatch.setattr(test_phase.postprocess, "run_and_postprocess", combos)
    dims = {"test.agents": [28, 56], "platform.workers": [4, 8], "platform.replicas": [1, 2]}
    cfg = SimpleNamespace(matrix={"dimensions": dims}, replay=True, monitoring=False)
    test_phase.run_matrix.__wrapped__(cfg)
    cells = combos.call_args.args[1]
    assert len({cell.artifact_dirname for cell in cells}) == 8
    assert cells[-1].overrides == {k: v[-1] for k, v in dims.items()}
    dims["platform.workers"] = [0]
    with pytest.raises(ValueError, match="positive"):
        test_phase.run_matrix.__wrapped__(cfg)
