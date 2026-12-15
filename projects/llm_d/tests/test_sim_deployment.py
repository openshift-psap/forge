from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import prepare_phase, runtime_config, test_phase

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PROJECT_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"

SIM_IMAGE = "ghcr.io/llm-d/llm-d-inference-sim:v0.12.0"

CONFIG_OVERRIDES = {
    # Pin the cluster name: without it, config.init falls back to live cluster
    # discovery (_get_cluster_from_configmap) in the child process, which can
    # reach the cluster pointed to by ~/.kube/config. No preset named
    # cluster_no-cluster exists, so no cluster config gets applied.
    "ci_job.cluster": "no-cluster",
    "runtime.kserve.dry_run": True,
    "caliper.postprocess.enabled": False,
    "cpt.kpi.labels.product_version": "RHOAI-XXX",
    "prom.capture.enabled": False,
    "agentic_review.enabled": False,
    "caliper.export.backend.mlflow.enabled": False,
    "caliper.export.notifications.enabled": False,
}


@pytest.fixture(autouse=True)
def _reset_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    env.init()
    core_config.project = None
    yield
    core_config.project = None


def _init_project_config() -> None:
    core_config.init(PROJECT_ORCHESTRATION_DIR, apply_cluster_config=False)


def _apply_smoke_sim() -> None:
    _init_project_config()
    core_config.project.apply_preset("smoke-sim")


def test_smoke_sim_preset_selects_simulator_profile() -> None:
    _apply_smoke_sim()

    assert runtime_config.get_deployment_profile_name() == "sim-x2"
    assert runtime_config.is_sim_deployment()
    assert runtime_config.get_model_name() == "Qwen/Qwen3-0.6B"
    assert runtime_config.get_benchmark_keys() == ["short"]

    # GPU-less, cache-less by design
    assert core_config.project.get_config("platform.cluster.skip_gpu_readiness", print=False)
    assert not core_config.project.get_config("model_cache.enabled", print=False)

    run_specs = runtime_config.get_run_specs()
    assert [spec.artifact_dirname for spec in run_specs] == ["llmd__short__sim-x2"]


def test_sim_template_replicas_come_from_profile_name() -> None:
    _apply_smoke_sim()

    profile = runtime_config.get_deployment_profile()
    assert profile["simulator"] is True
    assert profile["replicas"] == 2  # extracted from sim-x2, not deployments.defaults
    assert runtime_config.is_sim_deployment()


def test_bare_sim_profile_without_replica_suffix_fails_loudly() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.deployment_profile", "sim")

    with pytest.raises(ValueError, match="Could not extract replicas from profile name: sim"):
        runtime_config.get_deployment_profile()


@pytest.mark.parametrize(
    "profile_name", ["simple-tp4-x4", "approximate-prefix-cache", "distributed-default"]
)
def test_non_sim_profiles_are_not_sim(profile_name: str) -> None:
    _init_project_config()
    core_config.project.set_config("runtime.deployment_profile", profile_name)

    assert not runtime_config.is_sim_deployment()


def test_get_sim_config_requires_sim_deployment() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.deployment_profile", "approximate-prefix-cache")

    with pytest.raises(ValueError, match="non-simulator deployment"):
        runtime_config.get_sim_config()


def test_get_sim_config_defaults_model_name_to_runtime_model() -> None:
    _apply_smoke_sim()

    sim_cfg = runtime_config.get_sim_config()
    assert sim_cfg["name"] == "llm-d-sim"
    assert sim_cfg["image"] == SIM_IMAGE
    # The simulator advertises the run's model name: smoke requests and
    # GuideLLM need no special-casing.
    assert sim_cfg["model_name"] == "Qwen/Qwen3-0.6B"

    core_config.project.set_config("deployments.sim.model_name", "simulated-model")
    assert runtime_config.get_sim_config()["model_name"] == "simulated-model"


def test_deploy_sim_llmisvc_calls_toolbox_with_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_smoke_sim()

    monkeypatch.setattr(test_phase.wait_kserve_ready, "run", lambda **_kwargs: None)

    captured: dict[str, object] = {}

    def _fake_run(**kwargs):
        captured.update(kwargs)
        return "https://gateway.example.test/llm-d-sim"

    monkeypatch.setattr(test_phase.deploy_sim_llmisvc_command, "run", _fake_run)

    endpoint_url = test_phase._deploy_sim_llmisvc(runtime_config.get_sim_config())

    assert endpoint_url == "https://gateway.example.test/llm-d-sim"
    assert captured["namespace"] == "forge-llm-d"
    assert captured["name"] == "llm-d-sim"
    assert captured["model_name"] == "Qwen/Qwen3-0.6B"
    assert captured["image"] == SIM_IMAGE
    # The llm_d gateway, with the scheduler always in front of the simulator
    assert captured["gateway_name"] == "openshift-ai-inference"
    assert captured["gateway_namespace"] == "openshift-ingress"
    assert captured["gateway_status_address_name"] == "gateway-internal"
    assert captured["skip_router"] is False
    assert captured["replicas"] == 2
    assert captured["deploy_monitor"] is True


def test_deploy_sim_llmisvc_passes_config_overridden_replicas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply_smoke_sim()
    # Scaling outside the xN naming is done by overriding the template value
    # (e.g. via configOverrides) with a plain integer, which replaces FROM_NAME.
    core_config.project.set_config("deployments.templates.sim.replicas", 3)

    captured: dict[str, object] = {}

    def _fake_run(**kwargs):
        captured.update(kwargs)
        return "https://endpoint"

    monkeypatch.setattr(test_phase.wait_kserve_ready, "run", lambda **_kwargs: None)
    monkeypatch.setattr(test_phase.deploy_sim_llmisvc_command, "run", _fake_run)

    test_phase._deploy_sim_llmisvc(runtime_config.get_sim_config())

    assert captured["replicas"] == 3


def test_deploy_sim_llmisvc_rejects_reuse_existing() -> None:
    _apply_smoke_sim()
    core_config.project.set_config("runtime.kserve.reuse_existing", True)

    with pytest.raises(ValueError, match="reuse_existing"):
        test_phase._deploy_sim_llmisvc(runtime_config.get_sim_config())


def test_deploy_sim_llmisvc_rejects_tracing() -> None:
    _apply_smoke_sim()
    core_config.project.set_config("tracing.mode", "standard")

    with pytest.raises(ValueError, match="simulator deployment"):
        test_phase._deploy_sim_llmisvc(runtime_config.get_sim_config())


def test_prepare_model_cache_skipped_for_sim(monkeypatch: pytest.MonkeyPatch) -> None:
    _apply_smoke_sim()
    # Enabled on purpose: the code guard must protect non-preset runs too
    core_config.project.set_config("model_cache.enabled", True)

    calls: list[object] = []
    monkeypatch.setattr(test_phase, "prepare_model_cache", lambda: calls.append("cache"))

    test_phase._prepare_model_cache()
    assert calls == []

    # The prepare phase guard returns before any cluster access
    prepare_phase.prepare_model_cache()


def test_kpi_labels_flag_simulated_runs() -> None:
    _apply_smoke_sim()
    assert test_phase.extract_kpi_labels_from_config()["simulated"] == "true"

    _init_project_config()
    core_config.project.apply_preset("smoke")
    assert "simulated" not in test_phase.extract_kpi_labels_from_config()


def test_smoke_sim_dry_run_renders_no_vllm_manifest(tmp_path: Path):
    """The smoke-sim preset runs end-to-end in dry-run without rendering a manifest."""
    artifact_dir = tmp_path / "artifacts" / "smoke-sim"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    variable_overrides_path = artifact_dir / "000__ci_metadata" / "variable_overrides.yaml"
    variable_overrides_path.parent.mkdir(parents=True, exist_ok=True)
    variable_overrides_path.write_text(
        yaml.safe_dump(CONFIG_OVERRIDES, sort_keys=True),
        encoding="utf-8",
    )

    env_vars = os.environ.copy()
    env_vars["ARTIFACT_DIR"] = str(artifact_dir)
    env_vars.pop("KUBECONFIG", None)
    env_vars["FORGE_SKIP_CLUSTER_CHECK"] = "1"
    # CI sets PYTHONPATH to the workspace root so ci.py can import projects.*
    env_vars["PYTHONPATH"] = os.pathsep.join(
        [str(PROJECT_ROOT), env_vars.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)

    ci_script = PROJECT_ROOT / "projects" / "llm_d" / "orchestration" / "ci.py"
    result = subprocess.run(
        [sys.executable, str(ci_script), "--preset", "smoke-sim", "test"],
        capture_output=True,
        text=True,
        cwd=PROJECT_ROOT,
        env=env_vars,
        timeout=120,
    )

    assert result.returncode == 0, (
        f"CI command failed for preset smoke-sim:\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )

    # The simulator path renders no llm_d manifest and deploys nothing
    assert not list(artifact_dir.glob("**/llminferenceservice.yaml"))
    assert not list(artifact_dir.glob("**/*__deploy_llmisvc"))
    assert not list(artifact_dir.glob("**/*__deploy_sim_llmisvc"))
