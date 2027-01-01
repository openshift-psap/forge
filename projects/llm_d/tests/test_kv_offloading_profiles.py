"""KV-cache CPU (DRAM) offloading deployment profiles.

Covers the kv-offload-cpu-{64g,256g,512g} deployment profiles: the /dev/shm
volume, the OffloadingConnector args, the memory request reserving the CPU
tier's RAM, and the intelligent-routing scheduler.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import runtime_config
from projects.llm_d.orchestration.render_inference_service import (
    render_inference_service_from_parts,
)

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


def _render_manifest() -> dict:
    profile = runtime_config.get_deployment_profile()
    return render_inference_service_from_parts(
        config_dir=PROJECT_ORCHESTRATION_DIR,
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=profile,
        model_cache=runtime_config.get_model_cache_config(),
        deployment_profile_name=runtime_config.get_deployment_profile_name(),
    )


def _serving_container(manifest: dict) -> dict:
    return manifest["spec"]["template"]["containers"][0]


def _vllm_additional_args(manifest: dict) -> str:
    return next(
        item["value"]
        for item in _serving_container(manifest)["env"]
        if item["name"] == "VLLM_ADDITIONAL_ARGS"
    )


@pytest.mark.parametrize(
    ("preset", "shmem_size", "memory_request", "cpu_bytes"),
    [
        ("deployment-kv-offload-cpu-64g", "200Gi", "220Gi", 68719476736),
        ("deployment-kv-offload-cpu-256g", "300Gi", "320Gi", 274877906944),
        ("deployment-kv-offload-cpu-512g", "600Gi", "620Gi", 549755813888),
    ],
)
def test_kv_offload_profile_renders_offloading_deployment(
    preset: str, shmem_size: str, memory_request: str, cpu_bytes: int
) -> None:
    _init_project_config()
    core_config.project.apply_preset("nemotron3super-120b-fp8")
    core_config.project.apply_preset(preset)
    core_config.project.set_config("model_cache.enabled", False)

    assert runtime_config.get_deployment_profile_name() == preset.removeprefix("deployment-")

    # Topology comes from the model preset (topology_from_model)
    profile = runtime_config.get_deployment_profile()
    assert profile["replicas"] == 1
    assert profile["tensor_parallelism"] == 2

    manifest = _render_manifest()
    container = _serving_container(manifest)

    # Name stays within the 25-character k8s limit
    assert manifest["metadata"]["name"] == f"llm-d-{preset.removeprefix('deployment-')}"

    # /dev/shm emptyDir sized above the CPU tier
    volumes = manifest["spec"]["template"].get("volumes", [])
    shm_volume = next(vol for vol in volumes if vol["name"] == "shm")
    assert shm_volume["emptyDir"] == {"medium": "Memory", "sizeLimit": shmem_size}
    mounts = container.get("volumeMounts", [])
    assert {"name": "shm", "mountPath": "/dev/shm"} in mounts

    # Memory request reserves the /dev/shm budget plus headroom
    assert container["resources"]["requests"]["memory"] == memory_request

    # Offloading engine args
    vllm_args = _vllm_additional_args(manifest)
    assert "--kv-cache-metrics" in vllm_args
    assert (
        f'--kv-transfer-config=\'{{"kv_connector":"OffloadingConnector",'
        f'"kv_role":"kv_both",'
        f'"kv_connector_extra_config":{{"spec_name":"TieringOffloadingSpec",'
        f'"cpu_bytes_to_use":{cpu_bytes}}}}}\''
    ) in vllm_args
    # Prefix caching stays enabled (deployments default) for the connector
    assert "--enable-prefix-caching" in vllm_args

    # Pinned serving image shipping the OffloadingConnector
    assert container["image"] == "vllm/vllm-openai:v0.27.0"

    # Intelligent routing: the scheduler stays in the rendered manifest
    assert manifest["spec"]["router"]["scheduler"]["template"]["containers"][0]["name"] == "main"


def test_kv_offload_profile_requires_model_topology() -> None:
    _init_project_config()
    core_config.project.apply_preset("deployment-kv-offload-cpu-64g")

    with pytest.raises(ValueError, match="model topology"):
        runtime_config.get_deployment_profile()


def test_job_serving_image_override_wins_over_preset_baseline() -> None:
    """deployments.defaults.serving_image from a job override beats the preset baseline."""
    _init_project_config()
    core_config.project.apply_preset("nemotron3super-120b-fp8")
    core_config.project.apply_preset("deployment-kv-offload-cpu-256g")
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("deployments.defaults.serving_image", "example/custom:v1")

    manifest = _render_manifest()

    assert _serving_container(manifest)["image"] == "example/custom:v1"


def test_null_shmem_override_renders_no_shm_volume() -> None:
    """An explicit `deployments.defaults.shmem: null` disables the volume without crashing."""
    _init_project_config()
    core_config.project.apply_preset("deployment-approximate-prefix-cache")
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("deployments.defaults.shmem", None)

    manifest = _render_manifest()

    volumes = manifest["spec"]["template"].get("volumes", [])
    assert not any(vol.get("name") == "shm" for vol in volumes)


def test_shmem_defaults_apply_to_profiles_without_shmem() -> None:
    """deployments.defaults.shmem.size mounts /dev/shm on any standard profile."""
    _init_project_config()
    core_config.project.apply_preset("deployment-approximate-prefix-cache")
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("deployments.defaults.shmem", {"size": "64Gi"})

    manifest = _render_manifest()

    volumes = manifest["spec"]["template"]["volumes"]
    shm_volume = next(vol for vol in volumes if vol["name"] == "shm")
    assert shm_volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Gi"}
    mounts = _serving_container(manifest)["volumeMounts"]
    assert {"name": "shm", "mountPath": "/dev/shm"} in mounts


def test_standard_profile_without_shmem_renders_no_shm_volume() -> None:
    _init_project_config()
    core_config.project.apply_preset("deployment-approximate-prefix-cache")
    core_config.project.set_config("model_cache.enabled", False)

    manifest = _render_manifest()

    volumes = manifest["spec"]["template"].get("volumes", [])
    assert not any(vol.get("name") == "shm" for vol in volumes)
    assert "volumeMounts" not in _serving_container(manifest)
    assert "--kv-transfer-config" not in _vllm_additional_args(manifest)
    assert "--kv-cache-metrics" not in _vllm_additional_args(manifest)
