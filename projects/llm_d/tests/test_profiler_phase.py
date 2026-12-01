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

    def fail_prereqs(**_kwargs):
        raise RuntimeError("prerequisites not met")

    monkeypatch.setattr(profiler_phase, "verify_profiler_prereqs", fail_prereqs)

    # Must not raise: the failure is reported via a notification file only.
    profiler_phase.run_profiler_phase(
        endpoint_url="http://endpoint",
        llmisvc_name="llm-d-test",
        namespace="test-ns",
    )


def test_pod_selector_targets_the_workload_pods() -> None:
    selector = profiler_phase._pod_selector("llm-d-simple-tp1-x1")
    assert selector == (
        "app.kubernetes.io/name=llm-d-simple-tp1-x1,"
        "app.kubernetes.io/component=llminferenceservice-workload"
    )
