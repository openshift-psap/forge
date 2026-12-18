"""Tests for the opt-in deployment sharing between run_specs.

With runtime.share_deployment_between_run_specs enabled, run_specs with the
same model, deployment profile and namespace share one LLMInferenceService:
the first spec deploys it (and runs the cluster-level setup), later specs
reuse it, and only the last spec of each group removes it. This lets a
rhaiis-style multi-workload job pay the deployment cost once. Sharing is
off by default: per-workload deployment isolation is the llm_d methodology
(docs/benchmark-isolation.md), and benchmarks with deployment_overrides
never share.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import runtime_config, test_phase
from projects.llm_d.orchestration.runtime_config import RunSpec
from projects.llm_d.orchestration.test_phase import run_all_tests
from projects.llm_d.toolbox.cleanup_test_resources import main as cleanup_toolbox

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


def _run_spec(
    model: str, profile: str, benchmark: str | None, namespace: str = "test-ns"
) -> RunSpec:
    return RunSpec(
        model_name=model,
        model_slug=model.replace("/", "-"),
        deployment_profile_name=profile,
        deployment_profile_slug=profile,
        benchmark_key=benchmark,
        benchmark_slug=benchmark,
        namespace=namespace,
        artifact_dirname=f"llmd__{benchmark or 'default'}__{profile}",
    )


@contextmanager
def _null_run_spec_context():
    yield


def _capture_do_test_calls(monkeypatch, run_specs):
    calls = []

    def fake_do_test(**kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(test_phase, "do_test", fake_do_test)
    monkeypatch.setattr(runtime_config, "get_run_specs", lambda: run_specs)
    monkeypatch.setattr(
        runtime_config, "activate_run_spec", lambda run_spec: _null_run_spec_context()
    )
    monkeypatch.setattr(test_phase, "teardown_profiler_injector_after_all_tests", lambda: None)
    return calls


def _enable_sharing() -> None:
    core_config.project.set_config("runtime.share_deployment_between_run_specs", True)


def test_run_all_tests_does_not_share_deployments_by_default(monkeypatch):
    """Isolation is the default methodology (docs/benchmark-isolation.md):
    without the opt-in, every run_spec deploys and removes its own
    deployment, even with the same model, profile and namespace."""
    _init_project_config()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    assert run_all_tests() == 0

    assert all(call == {"reuse_deployment": False, "keep_deployment": False} for call in calls)


def test_run_all_tests_does_not_share_benchmarks_with_deployment_overrides(monkeypatch):
    """Benchmarks carrying deployment_overrides render their own manifest
    (e.g. a workload-specific --max-model-len): they must never reuse a
    deployment configured for another workload, even with sharing enabled."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)
    monkeypatch.setattr(
        runtime_config,
        "get_benchmark_deployment_overrides",
        lambda: {"vllm_extra": {"args": {"max_model_len": 8192}}},
    )

    assert run_all_tests() == 0

    assert all(call == {"reuse_deployment": False, "keep_deployment": False} for call in calls)


def test_run_all_tests_shares_deployment_between_matching_run_specs(monkeypatch):
    """With the opt-in, two workloads on the same model/profile/namespace
    share one deployment."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    assert run_all_tests() == 0

    # First spec deploys and keeps the deployment for the second one.
    assert calls[0] == {"reuse_deployment": False, "keep_deployment": True}
    # Second spec reuses the deployment and removes it at the end.
    assert calls[1] == {"reuse_deployment": True, "keep_deployment": False}


def test_run_all_tests_keeps_deployments_independent_per_model_or_profile(monkeypatch):
    """run_specs differing in model or profile do not share a deployment,
    even with sharing enabled."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("meta-llama/Llama-3.1-70B", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "intelligentrouting-tp1-x1", "profile1"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    assert run_all_tests() == 0

    assert all(call == {"reuse_deployment": False, "keep_deployment": False} for call in calls)


def test_run_all_tests_handles_non_contiguous_shared_deployments(monkeypatch):
    """A deployment shared by non-adjacent run_specs still reuses correctly."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("meta-llama/Llama-3.1-70B", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    assert run_all_tests() == 0

    # The first gpt-oss spec keeps the deployment for the later one...
    assert calls[0] == {"reuse_deployment": False, "keep_deployment": True}
    # ...the llama spec is independent...
    assert calls[1] == {"reuse_deployment": False, "keep_deployment": False}
    # ...and the later gpt-oss spec reuses it.
    assert calls[2] == {"reuse_deployment": True, "keep_deployment": False}


class _FakeOcResult:
    returncode = 0
    stdout = "deleted"
    stderr = ""


def _toolbox_args(tmp_path, *, delete_inference_service: bool = True):
    """Args for the cleanup toolbox tasks, as execute_tasks would build them.

    The tasks are called directly (not through the run() entrypoint): the
    entrypoint resolves tasks through the DSL ScriptManager, whose registry
    does not survive a full pytest session (core tests reset it).
    """
    from types import SimpleNamespace

    return SimpleNamespace(
        namespace="test-ns",
        inference_service_name="llm-d-simple-tp1-x1",
        smoke_pod_name="smoke-pod",
        benchmark_job_name="guidellm-benchmark",
        cleanup_all_llm_d_resources=False,
        delete_inference_service=delete_inference_service,
        artifact_dir=tmp_path,
    )


def test_cleanup_toolbox_keeps_deployment_when_requested(monkeypatch, tmp_path):
    """delete_inference_service=False keeps the LLMISVC, workloads and pods,
    while the per-run_spec resources (smoke pod, benchmark job) are still
    cleaned up."""
    oc_calls = []

    def fake_oc(*args, **kwargs):
        oc_calls.append(" ".join(str(arg) for arg in args))
        return _FakeOcResult()

    monkeypatch.setattr(cleanup_toolbox, "oc", fake_oc)
    monkeypatch.setattr(cleanup_toolbox.shell, "run", lambda *args, **kwargs: _FakeOcResult())

    args = _toolbox_args(tmp_path, delete_inference_service=False)
    ctx = type("Ctx", (), {"benchmark_name": "guidellm-benchmark"})()

    assert "Keeping" in cleanup_toolbox.delete_inference_service(args, ctx)
    assert "Keeping" in cleanup_toolbox.delete_workloads(args, ctx)
    assert "Keeping" in cleanup_toolbox.wait_for_workload_pods_deletion(args, ctx)
    cleanup_toolbox.delete_smoke_test_pod(args, ctx)
    cleanup_toolbox.delete_benchmark_resources(args, ctx)

    joined = "\n".join(oc_calls)
    # The deployment-scoped resources are kept.
    assert "llminferenceservice" not in joined
    assert "workload.kueue.x-k8s.io" not in joined
    # The per-run_spec resources are still cleaned up.
    assert "pod smoke-pod" in joined
    assert "job,pvc guidellm-benchmark" in joined


def test_cleanup_toolbox_deletes_deployment_by_default(monkeypatch, tmp_path):
    oc_calls = []

    def fake_oc(*args, **kwargs):
        oc_calls.append(" ".join(str(arg) for arg in args))
        return _FakeOcResult()

    monkeypatch.setattr(cleanup_toolbox, "oc", fake_oc)
    monkeypatch.setattr(cleanup_toolbox.shell, "run", lambda *args, **kwargs: _FakeOcResult())
    monkeypatch.setattr(cleanup_toolbox, "_llm_d_pods_gone", lambda namespace, name: True)

    args = _toolbox_args(tmp_path)
    ctx = type("Ctx", (), {"benchmark_name": "guidellm-benchmark"})()

    assert "Deleted" in cleanup_toolbox.delete_inference_service(args, ctx)
    cleanup_toolbox.delete_workloads(args, ctx)
    cleanup_toolbox.wait_for_workload_pods_deletion(args, ctx)

    joined = "\n".join(oc_calls)
    assert "delete llminferenceservice llm-d-simple-tp1-x1" in joined
    assert "workload.kueue.x-k8s.io" in joined


def test_cleanup_wrapper_passes_keep_deployment_to_the_toolbox(monkeypatch):
    _init_project_config()
    captured = {}

    def fake_toolbox_run(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(test_phase.cleanup_test_resources_command, "run", fake_toolbox_run)

    test_phase.cleanup_test_resources("llm-d-simple-tp1-x1", keep_deployment=True)

    assert captured["delete_inference_service"] is False
    assert captured["inference_service_name"] == "llm-d-simple-tp1-x1"

    test_phase.cleanup_test_resources("llm-d-simple-tp1-x1")

    assert captured["delete_inference_service"] is True


def test_trace_capture_refuses_reused_deployments(monkeypatch, tmp_path):
    _init_project_config()
    core_config.project.apply_preset("tracing-smoke")

    manifest = tmp_path / "llminferenceservice.yaml"
    manifest.write_text("apiVersion: serving.kserve.io/v1alpha1\nkind: LLMInferenceService\n")

    from projects.cluster.library.tracing.models import TracingConfigError

    with pytest.raises(TracingConfigError, match="fresh deployment"):
        test_phase._start_trace_capture(
            "llm-d-simple-tp1-x1", manifest_path=manifest, reuse_deployment=True
        )


def test_duplicate_benchmark_entries_never_share_without_opt_in(monkeypatch):
    """runtime.benchmark_key: [short, short] lists the same entry twice: the
    occurrence must be part of the key, so repeated measurements do not
    silently share a deployment while sharing is disabled."""
    _init_project_config()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "short"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "short"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    assert run_all_tests() == 0

    assert all(call == {"reuse_deployment": False, "keep_deployment": False} for call in calls)


def test_unresolvable_benchmark_does_not_block_other_entries(monkeypatch):
    """The key prepass resolves each benchmark's deployment overrides: a
    benchmark that cannot resolve must not raise in the prepass (blocking
    the valid entries) — it gets a unique key and its own do_test reports
    the failure."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    def unresolvable_overrides():
        raise KeyError("workloads.benchmarks.missing-entry")

    monkeypatch.setattr(
        runtime_config, "get_benchmark_deployment_overrides", unresolvable_overrides
    )

    assert run_all_tests() == 0
    assert len(calls) == 2

    # Unresolvable entries must not share (nor hold a deployment for others).
    assert all(call == {"reuse_deployment": False, "keep_deployment": False} for call in calls)


def test_failed_predecessor_disables_reuse_for_the_next_spec(monkeypatch):
    """A failed spec did not complete the shared setup (UWM/DCGM validation,
    start-of-run cleanup): the next spec with the same deployment key must
    run its own full setup instead of skipping it against a deployment that
    may not exist."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    exit_codes = iter([1, 0])

    def failing_then_ok(**kwargs):
        calls.append(kwargs)
        return next(exit_codes)

    monkeypatch.setattr(test_phase, "do_test", failing_then_ok)

    assert run_all_tests() == 1

    # The first spec keeps the deployment (a later spec shares its key)...
    assert calls[0] == {"reuse_deployment": False, "keep_deployment": True}
    # ...but since it failed, the second spec must not reuse: full setup.
    assert calls[1] == {"reuse_deployment": False, "keep_deployment": False}


def test_reuse_resumes_after_a_successful_reused_spec(monkeypatch):
    """A failure on a *reused* deployment must not break the chain for later
    specs: the deployment still exists, so reuse continues."""
    _init_project_config()
    _enable_sharing()
    run_specs = [
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile1"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "profile4"),
        _run_spec("openai/gpt-oss-120b", "simple-tp1-x1", "multi-turn"),
    ]
    calls = _capture_do_test_calls(monkeypatch, run_specs)

    exit_codes = iter([0, 1, 0])

    def mixed_results(**kwargs):
        calls.append(kwargs)
        return next(exit_codes)

    monkeypatch.setattr(test_phase, "do_test", mixed_results)

    assert run_all_tests() == 1

    assert calls[0] == {"reuse_deployment": False, "keep_deployment": True}
    assert calls[1] == {"reuse_deployment": True, "keep_deployment": True}
    # The deployment survived the failed middle spec: reuse continues.
    assert calls[2] == {"reuse_deployment": True, "keep_deployment": False}
