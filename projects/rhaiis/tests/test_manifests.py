from __future__ import annotations

from projects.rhaiis.orchestration.manifests import build_inferenceservice, build_servingruntime


def _build_isvc(
    *, profiler_ranges: str | None = None, node_selector: dict[str, str] | None = None
) -> dict:
    return build_inferenceservice(
        deployment_name="test-model",
        namespace="test-namespace",
        engine="vllm",
        engine_port=8080,
        accelerator="nvidia",
        gpu_count=1,
        replicas=1,
        cpu_request="4",
        memory_request="16Gi",
        storage_source="hf",
        storage_pvc="model-pvc",
        model_id="org/model",
        profiler_ranges=profiler_ranges,
        node_selector=node_selector,
    )


def test_build_inferenceservice_adds_configured_profiler_range() -> None:
    manifest = _build_isvc(profiler_ranges="1000-1010")

    assert manifest["metadata"]["annotations"]["vllm.profiler/ranges"] == "1000-1010"


def test_build_inferenceservice_omits_profiler_range_when_not_configured() -> None:
    manifest = _build_isvc()

    assert "vllm.profiler/ranges" not in manifest["metadata"]["annotations"]


def test_build_inferenceservice_adds_configured_node_selector() -> None:
    manifest = _build_isvc(node_selector={"kubernetes.io/hostname": "gpu-node-1"})

    assert manifest["spec"]["predictor"]["nodeSelector"] == {"kubernetes.io/hostname": "gpu-node-1"}


def test_build_inferenceservice_omits_node_selector_when_not_configured() -> None:
    for node_selector in (None, {}):
        manifest = _build_isvc(node_selector=node_selector)

        assert "nodeSelector" not in manifest["spec"]["predictor"]


def _build_sr(
    *,
    engine: str = "vllm",
    gpu_count: int = 1,
    shared_memory_size: str | None = None,
    engine_args: dict | None = None,
) -> dict:
    return build_servingruntime(
        deployment_name="test-model",
        namespace="test-namespace",
        model_id="org/model",
        serving_image="vllm/vllm-openai:test",
        engine=engine,
        engine_args=engine_args or {"tensor-parallel-size": gpu_count},
        engine_port=8080,
        storage_source="hf",
        gpu_count=gpu_count,
        shared_memory_size=shared_memory_size,
    )


def _shm_volume(manifest: dict) -> dict:
    volumes = manifest["spec"]["volumes"]
    assert len(volumes) == 1
    assert volumes[0]["name"] == "shared-memory"
    return volumes[0]


def _container(manifest: dict) -> dict:
    return manifest["spec"]["containers"][0]


def test_build_servingruntime_no_shm_volume_for_single_gpu() -> None:
    manifest = _build_sr(gpu_count=1)

    assert "volumes" not in manifest["spec"]
    assert "volumeMounts" not in _container(manifest)


def test_build_servingruntime_default_shm_volume_for_multi_gpu() -> None:
    manifest = _build_sr(gpu_count=2)

    volume = _shm_volume(manifest)
    assert volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Gi"}
    assert _container(manifest)["volumeMounts"] == [
        {"name": "shared-memory", "mountPath": "/dev/shm"}
    ]


def test_build_servingruntime_custom_shared_memory_size_mounts_for_single_gpu() -> None:
    manifest = _build_sr(gpu_count=1, shared_memory_size="300Gi")

    volume = _shm_volume(manifest)
    assert volume["emptyDir"] == {"medium": "Memory", "sizeLimit": "300Gi"}
    assert _container(manifest)["volumeMounts"] == [
        {"name": "shared-memory", "mountPath": "/dev/shm"}
    ]


def test_build_servingruntime_custom_shared_memory_size_overrides_multi_gpu_default() -> None:
    manifest = _build_sr(gpu_count=2, shared_memory_size="300Gi")

    assert _shm_volume(manifest)["emptyDir"]["sizeLimit"] == "300Gi"


def test_build_servingruntime_trtllm_default_shm_size() -> None:
    manifest = _build_sr(engine="trtllm")

    assert _shm_volume(manifest)["emptyDir"]["sizeLimit"] == "128Gi"


def test_build_servingruntime_trtllm_custom_shared_memory_size() -> None:
    manifest = _build_sr(engine="trtllm", shared_memory_size="300Gi")

    assert _shm_volume(manifest)["emptyDir"]["sizeLimit"] == "300Gi"


def test_build_servingruntime_renders_engine_args() -> None:
    manifest = _build_sr(
        engine_args={
            "tensor-parallel-size": 2,
            "kv-cache-metrics": True,
            "no-enable-log-requests": False,
            "kv-transfer-config": '{"kv_connector":"OffloadingConnector"}',
        }
    )

    args = _container(manifest)["args"]
    assert "--tensor-parallel-size=2" in args
    assert "--kv-cache-metrics" in args
    assert '--kv-transfer-config={"kv_connector":"OffloadingConnector"}' in args
    assert not any(a.startswith("--no-enable-log-requests") for a in args)


def test_build_servingruntime_skips_null_engine_args() -> None:
    manifest = _build_sr(
        engine_args={
            "tensor-parallel-size": 1,
            "enable-prefix-caching": None,
            "kv-transfer-config": None,
        }
    )

    args = _container(manifest)["args"]
    assert "--tensor-parallel-size=1" in args
    assert not any("prefix-caching" in a for a in args)
    assert not any("kv-transfer-config" in a for a in args)
