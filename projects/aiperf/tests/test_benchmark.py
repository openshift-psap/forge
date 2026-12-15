"""AI Perf execution contract and Caliper mapping."""

from __future__ import annotations

import json
from pathlib import Path
from subprocess import CalledProcessError

import pytest

from projects.aiperf.library.loadgenerator.rhaiis import AIPerfGenerator
from projects.aiperf.postprocess.results import AIPerfParser, compute_aiperf_kpis
from projects.aiperf.toolbox.run_aiperf_benchmark import main as aiperf_command
from projects.aiperf.toolbox.run_aiperf_benchmark.main import (
    DEFAULT_IMAGE,
    build_copy_pod,
    build_job_manifest,
    build_profile_command,
)
from projects.caliper.engine.model import BaseTestNode, UnifiedRunModel
from projects.llm_d.postprocess.llm_d.plugin import LlmDGuideLLMPlugin
from projects.rhaiis.orchestration import runtime_config as rhaiis_config
from projects.rhaiis.orchestration.loadgenerator.base import BenchmarkContext


def _profile(**overrides):
    values = dict(
        endpoint_url="http://model.example:8000",
        model_name="Qwen/Qwen3-0.6B",
        tokenizer=None,
        endpoint_type="chat",
        endpoint_path="/v1/chat/completions",
        streaming=True,
        concurrency=1,
        request_rate=None,
        request_count=10,
        input_tokens=128,
        output_tokens=64,
        dataset_type=None,
        fixed_schedule=False,
        fixed_schedule_auto_offset=False,
    )
    values.update(overrides)
    return build_profile_command(**values)


def test_profile_command_uses_summary_only_and_no_shell() -> None:
    command = _profile()
    assert command[:2] == ["aiperf", "profile"]
    assert command[command.index("--export-level") + 1] == "summary"
    assert "--synthetic-input-tokens-mean" in command
    assert "--concurrency" in command
    assert "sh" not in command


@pytest.mark.parametrize("flag", ["--url", "--model", "--artifact-dir", "-u", "-m"])
@pytest.mark.parametrize("equals", [False, True])
def test_extra_args_cannot_replace_structured_identity(flag, equals):
    args = [f"{flag}=other"] if equals else [flag, "other"]
    with pytest.raises(ValueError, match="cannot override"):
        _profile(extra_args=args)


def test_extra_args_require_a_load_mode():
    with pytest.raises(ValueError, match="Set concurrency"):
        _profile(concurrency=None, extra_args=["--verbose"])
    command = _profile(concurrency=None, extra_args=["--scenario", "agentx"])
    assert command[-2:] == ["--scenario", "agentx"]


def test_wait_deadlines_are_per_invocation(monkeypatch, tmp_path):
    import inspect
    from types import SimpleNamespace

    monkeypatch.setattr(aiperf_command, "oc_get_json", lambda *a, **kw: {"status": {}})
    monkeypatch.setattr(aiperf_command, "capture_job_state", lambda *a: None)
    monkeypatch.setattr(aiperf_command.time, "monotonic", lambda: 100)
    args = SimpleNamespace(name="audit", namespace="fixture", artifact_dir=tmp_path)
    wait = inspect.unwrap(aiperf_command.wait_for_completion)
    config = dict(aiperf_command.wait_for_completion._retry_config)
    assert wait(args, SimpleNamespace(wait_deadline=110)) is False
    with pytest.raises(RuntimeError, match="exceeded its timeout"):
        wait(args, SimpleNamespace(wait_deadline=90))
    assert wait(args, SimpleNamespace(wait_deadline=110)) is False
    assert aiperf_command.wait_for_completion._retry_config == config


_DNS_ERROR = b"Unable to connect to the server: dial tcp: lookup api.example: server misbehaving\n"


def _job_poll(monkeypatch, responses, deadline=300):
    import inspect
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setattr(aiperf_command, "oc_get_json", Mock(side_effect=responses))
    monkeypatch.setattr(aiperf_command.time, "monotonic", lambda: 100)
    args = SimpleNamespace(name="audit", namespace="fixture")
    ctx = SimpleNamespace(wait_deadline=deadline)
    wait = inspect.unwrap(aiperf_command.wait_for_completion)
    return lambda: wait(args, ctx)


def test_wait_active_job_resets_dns_retry_budget(monkeypatch):
    dns = CalledProcessError(1, "oc", stderr=_DNS_ERROR)
    active = {"status": {"active": 1}}
    poll = _job_poll(monkeypatch, [dns] * 5 + [active, dns, {"status": {"succeeded": 1}}])
    for _ in range(7):
        assert poll() is False
    assert poll() == "AI Perf Job audit completed"


@pytest.mark.parametrize(
    "stderr, retries",
    [
        (_DNS_ERROR, 5),
        (_DNS_ERROR + b"Error from server (Forbidden)", 0),
        (b"Error from server (NotFound)", 0),
        ("dial tcp: i/o timeout", 5),
    ],
)
def test_wait_raises_after_allowed_retries(monkeypatch, stderr, retries):
    poll = _job_poll(monkeypatch, [CalledProcessError(1, "oc", stderr=stderr)] * (retries + 1))
    for _ in range(retries):
        assert poll() is False
    with pytest.raises(CalledProcessError):
        poll()


def test_wait_does_not_retry_past_deadline(monkeypatch):
    poll = _job_poll(monkeypatch, [CalledProcessError(1, "oc", stderr=_DNS_ERROR)], deadline=105)
    with pytest.raises(CalledProcessError):
        poll()


def test_copy_pod_mounts_results_and_pins_benchmark_node():
    pod = build_copy_pod(
        name="bench-copy",
        namespace="fixture",
        pvc_name="bench-results",
        node_name="worker-1",
    )
    spec = pod["spec"]
    assert spec["nodeName"] == "worker-1"
    assert spec["restartPolicy"] == "Never"
    assert spec["volumes"] == [
        {"name": "results", "persistentVolumeClaim": {"claimName": "bench-results"}}
    ]
    assert spec["containers"][0]["volumeMounts"] == [{"name": "results", "mountPath": "/results"}]
    assert (
        "nodeName"
        not in build_copy_pod(name="bench-copy", namespace="fixture", pvc_name="bench-results")[
            "spec"
        ]
    )


def test_failure_capture_copies_run_log_and_pod_describe(monkeypatch, tmp_path):
    import inspect
    from types import SimpleNamespace

    run_log = "00:46:57 ERROR warmup failed\nTraceback (most recent call last):\n"

    def fake_get(kind, **kwargs):
        if kind == "pods":
            return {
                "items": [{"metadata": {"name": "bench-abc"}, "spec": {"nodeName": "worker-1"}}]
            }
        return {
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
            }
        }

    def fake_oc(*args, **kwargs):
        destination = kwargs.get("stdout_dest")
        if destination:
            body = run_log if args[0] == "exec" else "Name: bench-abc\n"
            destination.write_text(body, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(aiperf_command, "oc_get_json", fake_get)
    monkeypatch.setattr(aiperf_command, "oc", fake_oc)
    args = SimpleNamespace(name="bench", namespace="fixture", artifact_dir=tmp_path)
    ctx = SimpleNamespace(pvc_name="bench-results")

    result = inspect.unwrap(aiperf_command.capture_run_diagnostics)(args, ctx)

    assert "aiperf.log" in result
    assert (tmp_path / "artifacts" / "aiperf" / "aiperf.log").read_text() == run_log
    describe = tmp_path / "artifacts" / "aiperf" / "bench-abc.describe.txt"
    assert describe.exists()
    assert ctx.copy_pod == "bench-copy"


def test_failure_capture_never_masks_the_benchmark_error(monkeypatch, tmp_path):
    import inspect
    from types import SimpleNamespace

    def unavailable(*args, **kwargs):
        raise RuntimeError("PVC is not available")

    monkeypatch.setattr(aiperf_command, "benchmark_pod", lambda args: {})
    monkeypatch.setattr(aiperf_command, "ensure_copy_pod", unavailable)
    args = SimpleNamespace(name="bench", namespace="fixture", artifact_dir=tmp_path)

    result = inspect.unwrap(aiperf_command.capture_run_diagnostics)(args, SimpleNamespace())

    assert "no additional diagnostics" in result


def test_failure_capture_skipped_after_successful_extraction(monkeypatch, tmp_path):
    import inspect
    from types import SimpleNamespace

    def unexpected(*args, **kwargs):
        raise AssertionError("diagnostics should not run once the summary was extracted")

    monkeypatch.setattr(aiperf_command, "benchmark_pod", unexpected)
    monkeypatch.setattr(aiperf_command, "ensure_copy_pod", unexpected)
    args = SimpleNamespace(name="bench", namespace="fixture", artifact_dir=tmp_path)

    result = inspect.unwrap(aiperf_command.capture_run_diagnostics)(
        args, SimpleNamespace(summary_extracted=True)
    )

    assert "skipped" in result


def test_llmd_preserves_failed_kpi_status(monkeypatch):
    from types import SimpleNamespace

    from projects.caliper.engine.kpi import KpiComputationStatus
    from projects.llm_d.postprocess.llm_d import plugin as module

    failed = KpiComputationStatus.failure_status("unknown GPU", total_tests=2)
    failed.warnings = ["missing labels"]
    monkeypatch.setattr(module, "model_for_tool", lambda model, tool: model)
    monkeypatch.setattr(module.GuideLLMPlugin, "compute_kpis", lambda *a: ([], failed))
    monkeypatch.setattr(
        module, "compute_aiperf_kpis", lambda *a: ([], KpiComputationStatus.success_status(1))
    )
    _, status = LlmDGuideLLMPlugin().compute_kpis(SimpleNamespace())
    assert not status.success and status.status == "failed"
    assert status.message == "unknown GPU" and status.warnings == ["missing labels"]
    assert status.tests_processed == 1 and status.total_tests == 3


@pytest.mark.parametrize(
    "overrides",
    [
        {"concurrency": 1, "request_rate": 2.0},
        {"concurrency": None},
        {"request_count": 0},
        {"endpoint_url": "https://user:secret@model.example"},
        {"fixed_schedule_auto_offset": True},
    ],
)
def test_profile_command_rejects_invalid_inputs(overrides: dict) -> None:
    with pytest.raises(ValueError):
        _profile(**overrides)


def test_job_uses_prebuilt_quay_image_and_deadline() -> None:
    manifest = build_job_manifest(
        name="aiperf-smoke",
        namespace="bench",
        image=DEFAULT_IMAGE,
        pvc_name="aiperf-smoke-results",
        command=_profile(),
        timeout=300,
        image_pull_secret=None,
        dataset_url=None,
        dataset_sha256=None,
    )
    assert manifest["spec"]["activeDeadlineSeconds"] == 300
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == "quay.io/rh-ee-thibrahi/aiperf:0.12.0"
    assert container["command"][0] == "aiperf"
    assert "initContainers" not in manifest["spec"]["template"]["spec"]


def test_rhaiis_adapter_uses_aiperf_workload_and_tool_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(aiperf_command, "run", lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(
        rhaiis_config,
        "get_aiperf_config",
        lambda: {"image": DEFAULT_IMAGE, "timeout": 300, "pvc_size": "5Gi"},
    )
    context = BenchmarkContext(
        deployment_name="qwen-server",
        namespace="test-ns",
        endpoint_url="http://qwen-server.test-ns:8080",
        benchmark_cfg={},
        model_cfg={"hf_model_id": "Qwen/Qwen3-0.6B"},
        workload={"request_count": 10, "concurrency": 1, "timeout_seconds": 600},
        workload_key="aiperf-smoke",
        benchmark_timeout=14400,
    )

    generator = AIPerfGenerator()
    assert not generator.supports_warmup
    generator.run(context)

    assert calls[0]["name"] == "aiperf-bench-aiperf-smoke-qwen-server"
    assert calls[0]["image"] == DEFAULT_IMAGE
    assert calls[0]["timeout"] == 600
    assert calls[0]["request_count"] == 10
    assert calls[0]["concurrency"] == 1


def test_aiperf_summary_routes_to_tool_specific_kpis(tmp_path: Path) -> None:
    summary = tmp_path / "profile_export_aiperf.json"
    summary.write_text(
        json.dumps(
            {
                "request_count": {"unit": "requests", "avg": 10},
                "request_throughput": {"unit": "requests/sec", "avg": 2.5},
                "time_to_first_token": {"unit": "ms", "avg": 20, "p95": 35},
            }
        ),
        encoding="utf-8",
    )
    node = BaseTestNode(
        directory=tmp_path,
        test_path=Path("benchmark_aiperf-smoke"),
        artifact_paths=[summary],
        test_labels={"labels": {"benchmark_tool": "aiperf", "benchmark_key": "aiperf-smoke"}},
    )
    parsed = LlmDGuideLLMPlugin().parse([node])
    assert len(parsed.records) == 1
    assert parsed.records[0].run_identity == {"aiperf": True}
    model = UnifiedRunModel(
        plugin_module="projects.llm_d.postprocess.llm_d.plugin",
        base_directory=str(tmp_path),
        test_nodes=[node],
        unified_result_records=parsed.records,
    )
    rows, status = LlmDGuideLLMPlugin().compute_kpis(model)
    assert status.success
    by_id = {row.kpi_id: row for row in rows}
    assert by_id["aiperf_request_throughput_avg"].value == 2.5
    assert by_id["aiperf_time_to_first_token_p95"].unit == "ms"


def _full_latency_summary() -> dict:
    """Synthetic AI Perf 0.12.0 summary with all percentile fields."""
    return {
        "request_count": {"unit": "requests", "avg": 202},
        "error_request_count": {"unit": "requests", "avg": 0},
        "request_throughput": {"unit": "requests/sec", "avg": 3.18},
        "output_token_throughput": {"unit": "tokens/sec", "avg": 203.7},
        "time_to_first_token": {
            "unit": "ms",
            "avg": 190382.16,
            "p50": 201776.20,
            "p90": 239515.56,
            "p95": 247717.98,
            "p99": 259083.68,
        },
        "inter_token_latency": {
            "unit": "ms",
            "avg": 113.30,
            "p50": 94.02,
            "p90": 189.01,
            "p95": 252.19,
            "p99": 537.22,
        },
        "request_latency": {
            "unit": "ms",
            "avg": 250949.13,
            "p50": 240824.72,
            "p90": 332346.23,
            "p95": 385629.02,
            "p99": 501177.08,
        },
    }


def _make_aiperf_model(tmp_path: Path, summary: dict) -> UnifiedRunModel:
    artifact = tmp_path / "profile_export_aiperf.json"
    artifact.write_text(json.dumps(summary), encoding="utf-8")
    node = BaseTestNode(
        directory=tmp_path,
        test_path=Path("benchmark_aiperf"),
        artifact_paths=[artifact],
        test_labels={"labels": {"benchmark_tool": "aiperf"}},
    )
    parsed = AIPerfParser().parse([node])
    return UnifiedRunModel("aiperf", str(tmp_path), [node], parsed.records)


def test_all_latency_percentiles_exported(tmp_path: Path) -> None:
    """All five statistics (avg, p50, p90, p95, p99) export for each latency metric."""
    model = _make_aiperf_model(tmp_path, _full_latency_summary())
    rows, status = compute_aiperf_kpis(model)
    assert status.success
    by_id = {row.kpi_id: row for row in rows}

    expected_stats = ("avg", "p50", "p90", "p95", "p99")
    for metric in ("time_to_first_token", "inter_token_latency", "request_latency"):
        for stat in expected_stats:
            kpi_id = f"aiperf_{metric}_{stat}"
            assert kpi_id in by_id, f"Missing KPI: {kpi_id}"
            assert by_id[kpi_id].unit == "ms"
            assert by_id[kpi_id].higher_is_better is False


def test_latency_kpi_values_match_source(tmp_path: Path) -> None:
    """Exported values exactly match the source summary."""
    summary = _full_latency_summary()
    model = _make_aiperf_model(tmp_path, summary)
    rows, _ = compute_aiperf_kpis(model)
    by_id = {row.kpi_id: row for row in rows}

    assert by_id["aiperf_time_to_first_token_avg"].value == 190382.16
    assert by_id["aiperf_time_to_first_token_p50"].value == 201776.20
    assert by_id["aiperf_inter_token_latency_p99"].value == 537.22
    assert by_id["aiperf_request_latency_p90"].value == 332346.23


def test_missing_percentiles_skipped(tmp_path: Path) -> None:
    """Missing/null percentile fields are skipped without error."""
    summary = _full_latency_summary()
    del summary["time_to_first_token"]["p90"]
    summary["inter_token_latency"]["p99"] = None
    model = _make_aiperf_model(tmp_path, summary)
    rows, status = compute_aiperf_kpis(model)
    assert status.success
    by_id = {row.kpi_id: row for row in rows}

    assert "aiperf_time_to_first_token_p90" not in by_id
    assert "aiperf_inter_token_latency_p99" not in by_id
    # Other stats still present
    assert "aiperf_time_to_first_token_avg" in by_id
    assert "aiperf_time_to_first_token_p50" in by_id
    assert "aiperf_inter_token_latency_avg" in by_id


def test_count_throughput_exports_unchanged(tmp_path: Path) -> None:
    """Scalar count/throughput metrics still export only avg."""
    model = _make_aiperf_model(tmp_path, _full_latency_summary())
    rows, _ = compute_aiperf_kpis(model)
    by_id = {row.kpi_id: row for row in rows}

    assert by_id["aiperf_request_count_avg"].value == 202
    assert by_id["aiperf_request_count_avg"].unit == "requests"
    assert by_id["aiperf_request_count_avg"].higher_is_better is True
    assert by_id["aiperf_request_throughput_avg"].value == 3.18
    assert by_id["aiperf_output_token_throughput_avg"].value == 203.7
    # No percentile variants for count/throughput
    assert "aiperf_request_count_p50" not in by_id
    assert "aiperf_request_throughput_p95" not in by_id


def test_sweep_identity_preserves_scalar_kpis(tmp_path: Path) -> None:
    model = _make_aiperf_model(tmp_path, _full_latency_summary())
    scalar_rows, _ = compute_aiperf_kpis(model)
    assert all(not row.is_curve for row in scalar_rows)

    model.unified_result_records[0].distinguishing_labels["concurrency"] = "4"
    model.unified_result_records[0].distinguishing_labels["sweep_id"] = "test-sweep"
    rows, status = compute_aiperf_kpis(model)
    assert status.success
    assert len(rows) == len(scalar_rows)
    assert all(not row.is_curve for row in rows)
    scalars = {row.kpi_id: row for row in rows}
    for original in scalar_rows:
        scalar = scalars[original.kpi_id]
        assert scalar.value == original.value
        assert scalar.unit == original.unit
        assert scalar.labels["sweep_id"] == "test-sweep"
        assert scalar.labels["concurrency"] == "4"
        assert scalar.run_id == original.run_id


def test_missing_summary_and_wrong_units_fail(tmp_path: Path) -> None:
    node = BaseTestNode(
        directory=tmp_path,
        test_path=Path("benchmark_aiperf"),
        artifact_paths=[],
        test_labels={"labels": {"benchmark_tool": "aiperf"}},
    )
    with pytest.raises(ValueError, match="Expected one AI Perf summary"):
        AIPerfParser().parse([node])
    summary = tmp_path / "profile_export_aiperf.json"
    summary.write_text(
        json.dumps(
            {
                "request_count": {"unit": "requests", "avg": 1},
                "request_throughput": {"unit": "ms", "avg": 2},
            }
        ),
        encoding="utf-8",
    )
    node.artifact_paths.append(summary)
    parsed = AIPerfParser().parse([node])
    model = UnifiedRunModel("aiperf", str(tmp_path), [node], parsed.records)
    with pytest.raises(ValueError, match="unexpected unit"):
        compute_aiperf_kpis(model)
