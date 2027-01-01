import base64
import csv
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from opentelemetry.proto.trace.v1.trace_pb2 import Span

from projects.core.library.config import Config
from projects.mlflow.orchestration import test_phase
from projects.mlflow.postprocess.plugin import ReplayPlugin
from projects.mlflow.toolbox.run_k6_workload import dataset, main, metrics


def test_exact_selection():
    with dataset.SELECTION.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len({r["session"] for r in rows}) == 16
    assert all(int(r["failed_chat_spans"]) == 0 for r in rows)
    assert sum(int(r["spans"]) for r in rows) == 2109


@pytest.mark.parametrize("omit_usage_cost", [False, True])
def test_recorded_root_and_parent_order(omit_usage_cost):
    span = dict(
        name="chat",
        kind="SPAN_KIND_CLIENT",
        status={"code": 1, "message": None},
        start_time="2026-01-01T00:00:00Z",
        end_time="2026-01-01T00:00:02Z",
        events="[]",
        attributes={
            "gen_ai.usage.input_tokens": 10,
            "mlflow.llm.cost": '{"total_cost": 0.1}',
            "exgentic.cost": 0.1,
            "gen_ai.request.model": "model",
        },
        resource_attributes={"service.name": "agent"},
    )
    root = dict(span, span_id="a", parent_span_id=None)
    child = dict(span, span_id="b", parent_span_id="a", end_time="2026-01-01T00:00:01Z")
    row = dict(benchmark="swebench", session_id="example", harness="solo", spans=[root, child])
    expected = dict(harness="solo", spans="2", duration_s="2")
    spans = dataset.encode_session(row, expected, omit_usage_cost=omit_usage_cost)
    assert [(s["parent"], s["end"]) for s in spans] == [(1, 1000), (None, 2000)]
    expected_attributes = {"gen_ai.request.model"} if omit_usage_cost else span["attributes"].keys()
    for replay_span in spans:
        payload = Span.FromString(base64.b64decode(replay_span["span"]))
        assert {attribute.key for attribute in payload.attributes} == expected_attributes
    with pytest.raises(ValueError, match="differs"):
        dataset.encode_session(row, dict(expected, spans="3"))


def test_collector_counter_deltas():
    def collector(accepted, sent, queue=0, restarts=0):
        raw = (
            f"otelcol_receiver_accepted_spans {accepted}\n"
            f"otelcol_exporter_sent_spans {sent}\n"
            f"otelcol_exporter_queue_size {queue}"
        )
        return {"metrics": metrics.parse_metrics(raw), "restarts": restarts}

    first = {
        "time": 1,
        "collectors": {"one": collector(3, 3), "two": collector(5, 5)},
    }
    last = {
        "time": 6,
        "collectors": {"one": collector(13, 11, queue=1), "two": collector(9, 8)},
    }
    point = metrics.delta(first, last)
    assert (point["accepted"], point["sent"], point["queue"], point["seconds"]) == (14, 11, 1, 5)
    assert point["collectors"] == 2
    with pytest.raises(RuntimeError, match="restarted"):
        metrics.delta(
            first,
            {
                "time": 6,
                "collectors": {
                    "one": collector(13, 11, queue=1, restarts=1),
                    "two": collector(9, 8),
                },
            },
        )
    with pytest.raises(RuntimeError, match="reset"):
        metrics.delta(last, first)


@pytest.mark.parametrize("replicas", [1, 2, 4])
def test_collector_snapshot_aggregates_counters(monkeypatch, replicas):
    pods = [
        {
            "metadata": {"name": f"collector-{index}"},
            "status": {
                "containerStatuses": [{"name": "collector", "ready": True, "restartCount": 0}]
            },
        }
        for index in range(replicas)
    ]
    response = SimpleNamespace(
        stdout="otelcol_receiver_accepted_spans 7\notelcol_exporter_sent_spans 6\notelcol_exporter_queue_size 1"
    )
    monkeypatch.setattr(metrics, "oc_get_json", lambda *args, **kwargs: {"items": pods})
    monkeypatch.setattr(metrics, "oc", Mock(return_value=response))

    snapshot = metrics.snapshot("bench", expected_replicas=replicas)

    assert len(snapshot["collectors"]) == replicas
    assert (snapshot["accepted"], snapshot["sent"], snapshot["queue"]) == (
        7 * replicas,
        6 * replicas,
        replicas,
    )
    with pytest.raises(RuntimeError, match=f"Expected {replicas + 1} Collector pods"):
        metrics.snapshot("bench", expected_replicas=replicas + 1)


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
    ctx = SimpleNamespace(k6=k6, expected=10, peak_queue=1, drain_start=2)
    point = dict(
        seconds=5,
        queue=1,
        accepted=10,
        sent=8,
        failed=0,
        refused=0,
        enqueue_failed=0,
        collectors=2,
    )
    monkeypatch.setattr(main, "sample", lambda *_: point)
    assert main.finalize_metrics(args, ctx)[0] is False
    point.update(queue=0, failed=2)
    ctx.finalize_attempts = main.DRAIN_ATTEMPTS - 1
    warnings = []
    monkeypatch.setattr(
        main.user_notification,
        "warning",
        lambda name, message: warnings.append((name, message)),
    )
    assert "Delivery warning" in main.finalize_metrics(args, ctx)
    path = directory / "metrics.json"
    result = json.loads(path.read_text())
    assert result["otel_drain_seconds"] == 3
    assert result["delivery_percent"] == 80
    assert result["otel_undelivered_spans"] == 2
    assert result["delivery_warning"] is True
    assert warnings and warnings[0][0] == "replay-delivery"
    point.update(sent=10, failed=0)
    ctx.drain_start = None
    assert "Exported 10 spans" in main.finalize_metrics(args, ctx)
    assert json.loads(path.read_text())["otel_drain_seconds"] == 0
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
    assert records[0].metrics["total_exported_spans_per_second"] == 2
    assert records[0].metrics["k6_spans_per_second"] == 3
    kpis, _ = plugin.compute_kpis(model)
    assert kpis
    assert any(kpi.kpi_id == "otel_undelivered_spans" and kpi.value == 0 for kpi in kpis)
    report = plugin.visualize(model, tmp_path)[0]
    assert (tmp_path / report.path).is_file()
    assert (tmp_path / report.path).with_name("matrix.csv").is_file()


def test_matrix(monkeypatch):
    combos = Mock()
    monkeypatch.setattr(test_phase.postprocess, "run_and_postprocess", combos)
    dims = {
        "test.agents": [28, 56],
        "platform.workers": [4, 8],
        "platform.replicas": [1, 2],
        "platform.collector_replicas": [1, 2],
        "platform.collector_batch_size": [5, 512],
        "platform.collector_batch_timeout": ["1s", "5s"],
        "platform.collector_queue_size": [1000, 2000],
    }
    cfg = SimpleNamespace(
        matrix={"dimensions": dims}, replay=True, monitoring=False, agent_counts=""
    )
    test_phase.run_matrix.__wrapped__(cfg)
    cells = combos.call_args.args[1]
    assert len({cell.artifact_dirname for cell in cells}) == 128
    assert cells[-1].overrides == {k: v[-1] for k, v in dims.items()}
    dims["platform.workers"] = [0]
    with pytest.raises(ValueError, match="positive"):
        test_phase.run_matrix.__wrapped__(cfg)
    dims["platform.workers"] = [4, 8]
    dims["platform.collector_batch_timeout"] = [0]
    with pytest.raises(ValueError, match="nonempty strings"):
        test_phase.run_matrix.__wrapped__(cfg)


def test_preset_dimensions_expand_matrix(monkeypatch):
    combos = Mock()
    monkeypatch.setattr(test_phase.postprocess, "run_and_postprocess", combos)
    orchestration = Path(__file__).parents[1] / "orchestration"
    preset_config = Config(orchestration / "config.yaml")
    preset_config.config["presets"] = yaml.safe_load(
        (orchestration / "presets.d/presets.yaml").read_text()
    )
    preset_config.config["platform"] = {
        "postgresql_shared_buffers": "16GB",
        "postgresql_max_wal_size": "16GB",
        "postgresql_max_connections": 300,
        "postgresql_memory_request": "24Gi",
    }
    monkeypatch.setattr("projects.core.library.config.project", preset_config)
    cfg = SimpleNamespace(
        matrix={
            "dimensions": {
                "presets": [[], ["pg-image-defaults"]],
                "test.agents": [1024],
            }
        },
        replay=True,
        monitoring=False,
        agent_counts="",
    )

    test_phase.run_matrix.__wrapped__(cfg)

    cells = combos.call_args.args[1]
    assert len(cells) == 2
    assert cells[0].overrides == {"test.agents": 1024}
    assert cells[0].presets == ()
    assert cells[1].overrides == {
        "test.agents": 1024,
        "platform.postgresql_shared_buffers": "32MB",
        "platform.postgresql_max_wal_size": "1GB",
        "platform.postgresql_max_connections": 100,
        "platform.postgresql_memory_request": "",
    }
    assert cells[1].presets == ("pg-image-defaults",)

    cfg.matrix["dimensions"]["presets"] = []
    with pytest.raises(ValueError, match="nonempty"):
        test_phase.run_matrix.__wrapped__(cfg)


def test_agent_counts_expand_matrix(monkeypatch):
    combos = Mock()
    monkeypatch.setattr(test_phase.postprocess, "run_and_postprocess", combos)
    cfg = SimpleNamespace(
        matrix={"dimensions": {}}, replay=True, monitoring=False, agent_counts="1, 2, 4, 2"
    )
    test_phase.run_matrix.__wrapped__(cfg)
    cells = combos.call_args.args[1]
    assert [cell.overrides["test.agents"] for cell in cells] == [1, 2, 4]

    cfg.agent_counts = "1,nope"
    with pytest.raises(ValueError, match="only integers"):
        test_phase.run_matrix.__wrapped__(cfg)
