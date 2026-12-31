"""Tests for the llm_d PyTorch profiler phase."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.core.library import config as core_config
from projects.core.library import env
from projects.core.library.ci import ExitCategory, ExitStatus
from projects.core.notifications.provider import NotificationContext
from projects.guidellm.toolbox.run_guidellm_benchmark.main import check_guidellm_benchmark_result
from projects.llm_d.orchestration import nightly_slack, profiler_phase

PROJECT_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"
EPP_BUILD_DIGEST = "sha256:" + "a" * 64


@pytest.fixture(autouse=True)
def _reset_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", None)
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
    """Stub out every phase step; the upload metadata is written for real."""
    trace = tmp_path / "artifacts" / trace_name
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

    benchmark_kwargs: dict[str, object] = {}

    def fake_benchmark(**kwargs):
        benchmark_kwargs.update(kwargs)

    monkeypatch.setattr(profiler_phase, "run_guidellm_benchmark", fake_benchmark)

    captured: dict[str, object] = {"_benchmark": benchmark_kwargs}
    return captured


def _read_upload_metadata(tmp_path: Path) -> dict:
    import yaml as yaml_lib

    metadata_path = tmp_path / profiler_phase.UPLOAD_METADATA_FILENAME
    assert metadata_path.is_file(), f"expected upload metadata at {metadata_path}"
    return yaml_lib.safe_load(metadata_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("deployment_settings", "has_epp", "pytorch_enabled", "epp_enabled", "expected_events"),
    [
        pytest.param({}, False, True, True, ["opened", "PyTorch", "closed"], id="no-epp"),
        pytest.param(
            {"scheduler": {}},
            True,
            True,
            True,
            ["opened", "PyTorch", "closed", "EPP"],
            id="aggregated",
        ),
        pytest.param(
            {"scheduler": {}, "prefill": {"replicas": 2}, "decode": {"replicas": 2}},
            True,
            True,
            True,
            ["opened", "PyTorch", "closed", "EPP"],
            id="prefill-decode",
        ),
        pytest.param({"simulator": True}, True, False, True, ["EPP"], id="epp-only"),
        pytest.param(
            {"scheduler": {}}, True, True, False, ["opened", "PyTorch", "closed"], id="pytorch-only"
        ),
    ],
)
def test_profilers_run_in_order_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    deployment_settings: dict,
    has_epp: bool,
    pytorch_enabled: bool,
    epp_enabled: bool,
    expected_events: list[str],
) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", pytorch_enabled)
    core_config.project.set_config("profiler.epp_enabled", epp_enabled)
    if epp_enabled:
        core_config.project.set_config("runtime.requested_epp_digest", EPP_BUILD_DIGEST)
    core_config.project.set_config("burnin.enabled", False)
    burnin_seed = 9876
    core_config.project.set_config("burnin.seed", burnin_seed)
    _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)
    benchmark_seed = "kind=static,value=42"
    monkeypatch.setattr(
        profiler_phase.runtime_config,
        "get_benchmark_config",
        lambda: {"benchconf": "ref", "args": {"seed": benchmark_seed}},
    )
    monkeypatch.setattr(
        profiler_phase.runtime_config,
        "get_deployment_profile",
        lambda: {"tensor_parallelism": 1, **deployment_settings},
    )
    events = []
    runs = []
    checked_namespaces = []
    target = {"url": "https://epp.test.svc:9090/debug/pprof/profile", "seconds": 30}

    @contextmanager
    def fake_target(**kwargs):
        assert epp_enabled
        assert kwargs["seconds"] == 30
        yield target if has_epp else None

    def fake_benchmark(**kwargs):
        runs.append(kwargs)
        events.append("EPP" if "epp_cpu_profile" in kwargs else "PyTorch")
        if "epp_cpu_profile" in kwargs:
            with env.NextArtifactDir("run_guidellm_benchmark"):
                (env.ARTIFACT_DIR / profiler_phase.WORKLOAD_COMPLETED_MARKER).touch()
                profile_dir = env.ARTIFACT_DIR / "epp-profile"
                profile_dir.mkdir()
                name = "sample-23.pprof"
                (profile_dir / name).touch()
                (profile_dir / "other.pprof").touch()
                (profile_dir / "capture.json").write_text(json.dumps({"profile_file": name}))

    monkeypatch.setattr(profiler_phase, "epp_cpu_profile_target", fake_target)
    monkeypatch.setattr(profiler_phase, "run_guidellm_benchmark", fake_benchmark)
    monkeypatch.setattr(
        profiler_phase,
        "verify_profiler_prereqs",
        lambda *, namespace: checked_namespaces.append(namespace),
    )
    monkeypatch.setattr(
        profiler_phase,
        "enable_profiler_gate",
        lambda **kwargs: events.append("closed" if kwargs.get("disable") else "opened"),
    )

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert profiler_phase.workload_completed()
    assert events == expected_events
    assert checked_namespaces == (["test-ns"] if pytorch_enabled else [])
    assert all(run["skip_from_postprocessing"] for run in runs)
    run_dir = tmp_path / "artifacts"
    (metadata_path,) = run_dir.rglob(profiler_phase.UPLOAD_METADATA_FILENAME)
    assert metadata_path.parent == run_dir
    metadata = _read_upload_metadata(run_dir)
    artifacts = metadata["profiles"]
    assert [artifact["label"] for artifact in artifacts] == ["isl1000_osl1000"] * len(runs)
    assert [artifact["path"] for artifact in artifacts if artifact["kind"] == "pytorch"] == (
        ["trace_rank0_runisl1000_osl1000.json"] if pytorch_enabled else []
    )
    epp_artifacts = [artifact for artifact in artifacts if artifact["kind"] == "epp"]
    if "EPP" in expected_events:
        assert metadata["epp_image_digest"] == EPP_BUILD_DIGEST
        assert runs[-1]["epp_cpu_profile"] == target
        epp_args = runs[-1]["guidellm_args"]
        assert [arg for arg in epp_args if arg.startswith("--seed=")] == [
            f"--seed=kind=static,value={burnin_seed}"
        ]
        (artifact,) = epp_artifacts
        profile = run_dir / artifact["path"]
        assert profile.name == "sample-23.pprof"
        assert profile.is_file()
    else:
        assert not epp_artifacts
    if pytorch_enabled:
        assert f"--seed={benchmark_seed}" in runs[0]["guidellm_args"]
    if len(runs) == 2:
        assert [arg for arg in runs[0]["guidellm_args"] if not arg.startswith("--seed=")] == [
            arg for arg in runs[1]["guidellm_args"] if not arg.startswith("--seed=")
        ]


def test_metadata_receives_the_derived_gate_label(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The upload metadata must carry the gate labels actually used,
    including the benchconf-derived label when profiler.labels is empty."""
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)

    _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    metadata = _read_upload_metadata(tmp_path / "artifacts")
    assert [profile["label"] for profile in metadata["profiles"]] == ["isl1000_osl1000"]
    assert metadata["model_name"] == "openai/gpt-oss-120b"
    assert metadata["tp_size"] == 1


def test_metadata_receives_explicit_labels_when_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)
    core_config.project.set_config("profiler.labels", ["isl512_osl512"])

    _fake_phase_steps(monkeypatch, "trace_rank0_runisl512_osl512.json", tmp_path)

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    metadata = _read_upload_metadata(tmp_path / "artifacts")
    assert [profile["label"] for profile in metadata["profiles"]] == ["isl512_osl512"]


def test_failed_epp_capture_keeps_pytorch_upload_metadata(monkeypatch, tmp_path: Path) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)
    core_config.project.set_config("profiler.epp_enabled", True)
    trace_name = "trace_rank0_runisl1000_osl1000.json"
    _fake_phase_steps(monkeypatch, trace_name, tmp_path)
    monkeypatch.setattr(
        profiler_phase, "_run_epp_profiler", Mock(side_effect=RuntimeError("failed"))
    )

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d", namespace="ns"
    )

    metadata = _read_upload_metadata(tmp_path / "artifacts")
    assert metadata["profiles"] == [
        {"path": trace_name, "kind": "pytorch", "label": "isl1000_osl1000"}
    ]


@pytest.mark.parametrize("exit_code", [0, 1], ids=["profile-copy-failed", "guidellm-failed"])
def test_failed_epp_run_marks_only_successful_traffic_completed(
    monkeypatch, tmp_path: Path, caplog, exit_code: int
) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", False)
    core_config.project.set_config("profiler.epp_enabled", True)
    _fake_phase_steps(monkeypatch, "trace_rank0_runisl1000_osl1000.json", tmp_path)
    target = {"url": "https://epp.test.svc:9090/debug/pprof/profile", "seconds": 30}
    monkeypatch.setattr(profiler_phase, "epp_cpu_profile_target", lambda **_: nullcontext(target))

    def failed_benchmark(**kwargs):
        with env.NextArtifactDir("run_guidellm_benchmark"):
            args = SimpleNamespace(use_pvc=False, artifact_dir=env.ARTIFACT_DIR, **kwargs)
            ctx = SimpleNamespace(
                main_container_exit_codes={"pod": exit_code}, benchmark_name="epp"
            )
            check_guidellm_benchmark_result(args, ctx)
            raise RuntimeError("EPP profile copy failed")

    monkeypatch.setattr(profiler_phase, "run_guidellm_benchmark", failed_benchmark)
    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d", namespace="ns"
    )

    assert profiler_phase.workload_completed() is (exit_code == 0)
    expected_error = "EPP profile copy failed" if exit_code == 0 else "failed: pod (exit 1)"
    assert expected_error in caplog.text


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


def test_phase_does_not_upload_traces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The test phase captures, it does not export: no S3 call from the phase,
    and the captured traces stay in the artifacts for the post-test export."""
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)

    unexpected_upload = Mock()
    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3",
        unexpected_upload,
    )

    trace_name = "trace_rank0_runisl1000_osl1000.json"
    _fake_phase_steps(monkeypatch, trace_name, tmp_path)

    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint", llmisvc_name="llm-d-test", namespace="test-ns"
    )

    assert (tmp_path / "artifacts" / trace_name).is_file()
    unexpected_upload.assert_not_called()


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


def _write_capture(tmp_path: Path, trace_name: str = "trace_rank0_runisl1000_osl1000.json") -> Path:
    """Lay out a captured trace + upload metadata as the test phase writes them."""
    traces_dir = tmp_path / "artifacts" / "traces"
    traces_dir.mkdir(parents=True)
    (traces_dir / trace_name).touch()
    (traces_dir / profiler_phase.UPLOAD_METADATA_FILENAME).write_text(
        yaml.safe_dump(
            {
                "model_name": "openai/gpt-oss-120b",
                "accelerator": "H100",
                "tp_size": 1,
                "version": "vLLM-0.24.0",
                "profile_labels": ["isl1000_osl1000"],
                "s3_bucket": "psap-dashboard-data",
                "s3_prefix": "pytorch-profiles/llm-d",
                "vault": "psap-forge-dashboard-s3",
                "credentials_file": "aws.credentials",
            },
            sort_keys=False,
        )
    )
    return traces_dir


def test_upload_captured_traces_is_a_noop_without_captures(tmp_path: Path) -> None:
    _init_project_config()

    # Must not raise and must not touch S3.
    profiler_phase.upload_captured_traces(tmp_path)


def test_upload_captured_traces_uploads_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _init_project_config()
    traces_dir = _write_capture(tmp_path)
    trace = traces_dir / "trace_rank0_runisl1000_osl1000.json"

    uploaded: dict[str, object] = {}

    def fake_upload(profiles, **kwargs):
        uploaded.update(kwargs)
        uploaded["profiles"] = profiles
        return {
            "status": "success",
            "uploaded": len(profiles),
            "uploaded_files": [profile.path for profile in profiles],
        }

    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3", fake_upload
    )

    profiler_phase.upload_captured_traces(tmp_path)

    # The export uses the metadata captured by the test phase...
    assert uploaded["model_name"] == "openai/gpt-oss-120b"
    assert uploaded["version"] == "vLLM-0.24.0"
    assert uploaded["s3_prefix"] == "pytorch-profiles/llm-d"
    (profile,) = uploaded["profiles"]
    assert (profile.path, profile.kind, profile.label) == (trace, "pytorch", "isl1000_osl1000")
    # ...and removes the local traces after the verified upload.
    assert not trace.exists()
    # The metadata stays for auditing.
    assert (traces_dir / profiler_phase.UPLOAD_METADATA_FILENAME).is_file()


def test_upload_captured_traces_failure_notifies_and_keeps_traces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _init_project_config()
    traces_dir = _write_capture(tmp_path)
    trace = traces_dir / "trace_rank0_runisl1000_osl1000.json"

    def failing_upload(_trace_files, **_kwargs):
        return {"status": "failed", "error": "s3 down", "uploaded": 0}

    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3", failing_upload
    )

    with pytest.raises(RuntimeError, match="1 benchmark run"):
        profiler_phase.upload_captured_traces(tmp_path)

    # The captured data survives the failed export.
    assert trace.is_file()

    notifications_dir = env.BASE_ARTIFACT_DIR / "000__ci_metadata" / "notifications"
    assert (notifications_dir / "000__profiler-trace-upload-failed.txt").is_file()


def test_epp_nightly_s3_failure_is_reported_in_slack_as_warning(monkeypatch, tmp_path):
    _init_project_config()
    run_dir = _write_capture(tmp_path, trace_name="epp-cpu-0.pprof")
    profile = run_dir / "epp-cpu-0.pprof"
    metadata = _read_upload_metadata(run_dir)
    metadata["epp_image_digest"] = EPP_BUILD_DIGEST
    metadata["profiles"] = [{"path": profile.name, "kind": "epp", "label": "nightly-llm-d"}]
    (run_dir / profiler_phase.UPLOAD_METADATA_FILENAME).write_text(yaml.safe_dump(metadata))
    monkeypatch.setattr(
        "projects.kserve.library.profiler_upload.upload_profiler_traces_to_s3",
        lambda *_args, **_kwargs: {
            "status": "failed",
            "error": f"EPP CPU profile upload failed for {profile.name}: AccessDenied",
        },
    )

    profiler_phase.upload_captured_traces(tmp_path)

    assert profile.is_file()
    core_config.project.set_config("caliper.export.from", str(tmp_path))
    context = NotificationContext({}, "completed", "llm_d", artifact_dir=tmp_path)
    message = nightly_slack.EppNightlySlackProvider().format_message(context)
    assert "nightly completed with a profiler upload warning" in message
    assert "EPP CPU profile S3 upload failed" in message
    assert f"{profile.name}: AccessDenied" in message


@pytest.mark.parametrize(
    ("failed_kind", "epp_digest"),
    [
        pytest.param(None, None, id="manual-success"),
        pytest.param(None, EPP_BUILD_DIGEST, id="nightly-success"),
        pytest.param("PyTorch trace", EPP_BUILD_DIGEST, id="nightly-pytorch-fails"),
        pytest.param("EPP CPU profile", EPP_BUILD_DIGEST, id="nightly-epp-fails"),
    ],
)
def test_upload_profiles_with_one_s3_client(monkeypatch, tmp_path, caplog, failed_kind, epp_digest):
    _init_project_config()
    run_dir = _write_capture(tmp_path)
    trace = run_dir / "trace_rank0_runisl1000_osl1000.json"
    epp = run_dir / "sample-23.pprof"
    epp.touch()
    metadata_path = run_dir / profiler_phase.UPLOAD_METADATA_FILENAME
    metadata = _read_upload_metadata(run_dir)
    label = metadata.pop("profile_labels")[0]
    metadata["profiles"] = [
        {"path": epp.name, "kind": "epp", "label": label},
        {"path": trace.name, "kind": "pytorch", "label": label},
    ]
    if epp_digest:
        metadata["epp_image_digest"] = epp_digest
    metadata_path.write_text(yaml.safe_dump(metadata))

    prefix = "pytorch-profiles/llm-d/H100/openai--gpt-oss-120b/tp1/vLLM-0.24.0/isl1000_osl1000"
    epp_folder = f"epp/{epp_digest}" if epp_digest else "epp"
    keys = {
        "EPP CPU profile": f"{prefix}/{epp_folder}/{epp.name}",
        "PyTorch trace": f"{prefix}/{trace.name}",
    }

    class ObjectNotFoundError(Exception):
        response = {"ResponseMetadata": {"HTTPStatusCode": 404}}

    s3 = Mock()
    s3.head_object.side_effect = ObjectNotFoundError
    client = Mock(return_value=s3)
    monkeypatch.setattr("projects.caliper.cli.s3_export.get_aws_credentials", lambda *_: "/creds")
    monkeypatch.setattr("projects.caliper.cli.s3_export.create_s3_client", client)
    # The toolbox CI suite runs without the optional Caliper AWS SDK.
    monkeypatch.setitem(
        sys.modules, "botocore.exceptions", SimpleNamespace(ClientError=ObjectNotFoundError)
    )
    caplog.set_level("INFO")

    if failed_kind:

        def upload_file(_path, _bucket, key, **_kwargs):
            if key == keys[failed_kind]:
                raise OSError("upload unavailable")

        s3.upload_file.side_effect = upload_file
        core_config.project.set_config("caliper.export.from", str(tmp_path))
        if failed_kind == "EPP CPU profile" and epp_digest:
            profiler_phase.upload_captured_traces(tmp_path)
            finish_reason = "completed"
        else:
            with pytest.raises(RuntimeError, match=f"{failed_kind} upload failed") as error:
                profiler_phase.upload_captured_traces(tmp_path)
            status = ExitStatus()
            status.add(1, ExitCategory.TEST_FAILURE, f"Test failed: {error.value}")
            status.save(tmp_path / "01__test" / "000__ci_metadata")
            finish_reason = "failed"
        assert f"{failed_kind} upload failed" in caplog.text
        context = NotificationContext({}, finish_reason, "llm_d", artifact_dir=tmp_path)
        message = nightly_slack.EppNightlySlackProvider().format_message(context)
        assert "S3 upload failed" in message
        assert f"{failed_kind} upload failed" in message
        assert "upload unavailable" in message
    else:
        profiler_phase.upload_captured_traces(tmp_path)

    client.assert_called_once_with("/creds")
    assert sorted(call.args[2] for call in s3.upload_file.call_args_list) == sorted(keys.values())
    for kind in keys:
        if kind != failed_kind:
            assert f"Uploaded {kind} to s3://" in caplog.text

    s3.upload_file.reset_mock(side_effect=True)
    profiler_phase.upload_captured_traces(tmp_path)
    assert [call.args[2] for call in s3.upload_file.call_args_list] == (
        [keys[failed_kind]] if failed_kind else []
    )
    assert epp.is_file()
    assert all(profile["uploaded"] for profile in _read_upload_metadata(run_dir)["profiles"])


def test_upload_captured_traces_skips_metadata_without_traces(tmp_path: Path) -> None:
    _init_project_config()
    traces_dir = _write_capture(tmp_path)
    (traces_dir / "trace_rank0_runisl1000_osl1000.json").unlink()

    # Traces already gone (e.g. a previous export): skip, do not fail.
    profiler_phase.upload_captured_traces(tmp_path)
