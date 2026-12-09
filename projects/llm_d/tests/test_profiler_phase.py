"""Tests for the llm_d PyTorch profiler phase."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import profiler_phase

PROJECT_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"


@pytest.fixture(autouse=True)
def _reset_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    env.init()
    core_config.project = None
    # Module state: the workload-completed flag must not leak between tests.
    monkeypatch.setattr(profiler_phase, "_profiler_workload_completed", False)
    yield
    core_config.project = None


def _init_project_config() -> None:
    core_config.init(PROJECT_ORCHESTRATION_DIR, apply_cluster_config=False)


BENCHCONF_SPEC = yaml.safe_load(
    """
metadata:
  labels:
    name: concurrent-1k-1k-equal
spec:
  backend:
    kind: openai_http
    request_format: /v1/chat/completions
  profile:
    kind: concurrent
  data:
  - kind: synthetic_text
    prompt_tokens: 1000
    output_tokens: 1000
  constraints:
  - kind: max_duration
    seconds: 275
benchmarks:
- profile.streams: 1
- profile.streams: 300
"""
)

BENCHCONF_MULTITURN_SPEC = yaml.safe_load(
    """
spec:
  backend:
    kind: openai_http
    request_format: /v1/chat/completions
  data:
  - kind: synthetic_text
    prompt_tokens: 128
    output_tokens: 128
    turns: 5
    prefix_buckets:
    - prefix_count: 10000
      prefix_tokens: 512
"""
)


def test_derive_gate_label_from_benchconf() -> None:
    assert profiler_phase.derive_gate_label(BENCHCONF_SPEC) == "isl1000_osl1000"


def test_derive_gate_label_requires_token_counts() -> None:
    spec = {"spec": {"data": [{"kind": "synthetic_text"}]}}
    with pytest.raises(ValueError, match="prompt_tokens/output_tokens"):
        profiler_phase.derive_gate_label(spec)


def test_derive_gate_label_requires_data_entries() -> None:
    with pytest.raises(ValueError, match="no data entries"):
        profiler_phase.derive_gate_label({"spec": {}})


def test_data_arg_passes_scalar_fields() -> None:
    data_arg = profiler_phase._data_arg(BENCHCONF_SPEC)
    assert data_arg == "kind=synthetic_text,prompt_tokens=1000,output_tokens=1000"


def test_data_arg_flattens_prefix_buckets() -> None:
    data_arg = profiler_phase._data_arg(BENCHCONF_MULTITURN_SPEC)
    assert "turns=5" in data_arg
    assert "prefix_buckets[0].prefix_count=10000" in data_arg
    assert "prefix_buckets[0].prefix_tokens=512" in data_arg


def test_build_profiler_args() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("profiler.rates", [200])
    core_config.project.set_config("profiler.max_seconds", 200)

    args = profiler_phase.build_profiler_args(
        {"args": {"backend": "request_format=/v1/completions"}},
        BENCHCONF_SPEC,
    )

    assert "--backend=request_format=/v1/completions" in args
    assert "--data=kind=synthetic_text,prompt_tokens=1000,output_tokens=1000" in args
    assert "--rate=200" in args
    assert "--max-seconds=200" in args
    assert any(
        arg.startswith("--tokenizer=kind=huggingface_auto,model=openai/gpt-oss-120b")
        for arg in args
    )


def test_build_profiler_args_falls_back_to_benchconf_backend() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("profiler.rates", [50])
    core_config.project.set_config("profiler.max_seconds", 60)

    args = profiler_phase.build_profiler_args({}, BENCHCONF_SPEC)

    assert "--backend=kind=openai_http,request_format=/v1/chat/completions" in args


def test_validate_config_requires_version() -> None:
    _init_project_config()
    with pytest.raises(ValueError, match="profiler.version is required"):
        profiler_phase.validate_config()

    core_config.project.set_config("profiler.version", "vLLM-0.24.0")
    profiler_phase.validate_config()


def test_profiler_failure_is_non_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)

    def fail_prereqs(**_kwargs):
        raise RuntimeError("prerequisites not met")

    monkeypatch.setattr(profiler_phase, "verify_profiler_prereqs", fail_prereqs)

    # Must not raise: the failure is reported via a notification file only.
    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint",
        llmisvc_name="llm-d-test",
        namespace="test-ns",
    )

    # The workload never ran, so burn-in must not consider the model primed.
    assert not profiler_phase.workload_completed()


def test_run_profiler_phase_is_a_noop_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disabled profiler must not verify prerequisites or notify failures.

    do_test calls the entrypoint unconditionally; without the guard every
    regular (non-profiler) run would fail prerequisite verification — the
    injector is never deployed — and emit a spurious failure notification.
    """
    _init_project_config()

    def fail_prereqs(**_kwargs):
        raise AssertionError("prerequisites must not be checked when the profiler is disabled")

    monkeypatch.setattr(profiler_phase, "verify_profiler_prereqs", fail_prereqs)

    # Must not raise and must not run anything.
    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint",
        llmisvc_name="llm-d-test",
        namespace="test-ns",
    )

    assert not profiler_phase.workload_completed()


def test_pod_selector_targets_the_workload_pods() -> None:
    selector = profiler_phase._pod_selector("llm-d-simple-tp1-x1")
    assert selector == (
        "app.kubernetes.io/name=llm-d-simple-tp1-x1,"
        "app.kubernetes.io/component=llminferenceservice-workload"
    )


class _CopyResult:
    def __init__(self, traces: list[Path]):
        self.copied_traces = traces


def _fake_phase_steps(
    monkeypatch: pytest.MonkeyPatch, trace_name: str, tmp_path: Path
) -> dict[str, object]:
    """Stub out every phase step except the upload; capture the upload kwargs."""
    trace = tmp_path / trace_name
    trace.touch()

    monkeypatch.setattr(profiler_phase, "verify_profiler_prereqs", lambda **_k: None)
    monkeypatch.setattr(profiler_phase, "enable_profiler_gate", lambda **_k: None)
    monkeypatch.setattr(profiler_phase, "copy_profiler_traces", lambda **_k: _CopyResult([trace]))
    monkeypatch.setattr(profiler_phase, "_benchconf_spec", lambda _cfg: BENCHCONF_SPEC)
    monkeypatch.setattr(profiler_phase, "get_model_name", lambda: "openai/gpt-oss-120b")
    monkeypatch.setattr(
        profiler_phase.runtime_config, "get_benchmark_config", lambda: {"benchconf": "ref"}
    )
    monkeypatch.setattr(profiler_phase.runtime_config, "get_benchmark_keys", lambda: ["smoke"])
    monkeypatch.setattr(
        profiler_phase.runtime_config,
        "get_deployment_profile",
        lambda: {"tensor_parallelism": 1},
    )

    captured: dict[str, object] = {}
    benchmark_kwargs: dict[str, object] = {}

    def fake_benchmark(**kwargs):
        benchmark_kwargs.update(kwargs)

    monkeypatch.setattr(profiler_phase, "run_guidellm_benchmark", fake_benchmark)

    def fake_upload(traces, **kwargs):
        captured.update(kwargs)
        captured["_traces"] = list(traces)
        return {"status": "success", "uploaded": len(traces)}

    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3", fake_upload
    )
    captured["_benchmark"] = benchmark_kwargs
    return captured


def test_upload_receives_the_derived_gate_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The upload must match traces against the gate labels actually used,
    including the benchconf-derived label when profiler.labels is empty."""
    _init_project_config()

    captured = _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)

    profiler_phase._run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert captured["profile_labels"] == ["isl1000_osl1000"]


def test_upload_receives_explicit_labels_when_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.labels", ["isl512_osl512"])

    captured = _fake_phase_steps(monkeypatch, "trace_rank0_runisl512_osl512.json", tmp_path)

    profiler_phase._run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert captured["profile_labels"] == ["isl512_osl512"]


def test_profiler_run_is_excluded_from_postprocessing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The profiler's GuideLLM run must not be ingested as benchmark data."""
    _init_project_config()

    captured = _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)

    profiler_phase._run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert captured["_benchmark"]["skip_from_postprocessing"] is True


def test_workload_completed_after_successful_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Burn-in may be skipped only after the profiler actually drove the model."""
    _init_project_config()

    _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)
    assert not profiler_phase.workload_completed()

    profiler_phase._run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert profiler_phase.workload_completed()


def test_workload_not_completed_when_upload_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The model stays primed for the benchmark when only the upload fails."""
    _init_project_config()

    _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)

    def failing_upload(_traces, **_kwargs):
        return {"status": "failed", "error": "s3 down", "uploaded": 0}

    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3", failing_upload
    )

    with pytest.raises(RuntimeError, match="upload"):
        profiler_phase._run_profiler_phase(
            endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
        )

    # The workload ran; the upload failure must not un-prime the model.
    assert profiler_phase.workload_completed()


def test_build_profiler_args_without_benchconf_uses_benchmark_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit profiler.labels with no benchconf: the benchmark's own
    --backend/--data arguments must be retained as-is."""
    _init_project_config()
    monkeypatch.setattr(
        profiler_phase,
        "build_guidellm_args",
        lambda _cfg: [
            "--backend=request_format=/v1/completions",
            "--data=kind=synthetic_text,prompt_tokens=128,output_tokens=128",
        ],
    )
    monkeypatch.setattr(profiler_phase, "get_model_name", lambda: "openai/gpt-oss-120b")

    args = profiler_phase.build_profiler_args({}, None)

    assert "--backend=request_format=/v1/completions" in args
    data_args = [arg for arg in args if arg.startswith("--data=")]
    assert data_args == ["--data=kind=synthetic_text,prompt_tokens=128,output_tokens=128"]


def test_build_profiler_args_without_benchconf_fails_clearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()
    monkeypatch.setattr(profiler_phase, "build_guidellm_args", lambda _cfg: [])

    with pytest.raises(ValueError, match="--backend"):
        profiler_phase.build_profiler_args({}, None)


def test_workload_completed_resets_between_run_specs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """run_all_tests drives several do_test calls in one process; a flag left
    over from a successful run_spec must not mark the next run_spec's model as
    primed when its own profiler phase failed before driving the workload."""
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)
    core_config.project.set_config("profiler.version", "vLLM-0.24.0")

    # First run_spec: the phase completes end to end.
    captured = _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)
    assert captured

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-a", namespace="ns-a"
    )
    assert profiler_phase.workload_completed()

    # Second run_spec: prerequisites fail before any workload is driven.
    def fail_prereqs(**_kwargs):
        raise RuntimeError("prerequisites not met")

    monkeypatch.setattr(profiler_phase, "verify_profiler_prereqs", fail_prereqs)

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-b", namespace="ns-b"
    )

    # The stale True from the first run_spec must not survive: this run_spec's
    # model was never primed, so burn-in must still run.
    assert not profiler_phase.workload_completed()
