from __future__ import annotations

from projects.rhaiis.orchestration.manifests import (
    build_inferenceservice,
    build_servingruntime,
)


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


def _build_runtime(*, router: bool) -> dict:
    return build_servingruntime(
        deployment_name="test-model",
        namespace="test-namespace",
        model_id="org/model",
        serving_image="vllm/vllm-openai:test",
        engine="vllm",
        engine_args={
            "tensor-parallel-size": 4,
            "data-parallel-size": 2,
            "data-parallel-multi-port-external-lb": True,
        },
        engine_port=8100,
        storage_source="hf",
        gpu_count=8,
        router_config=(
            {
                "enabled": True,
                "port": 8080,
                "policy": "sticky_least_loaded",
            }
            if router
            else None
        ),
    )


def test_build_servingruntime_router_wraps_engine_and_router() -> None:
    manifest = _build_runtime(router=True)
    container = manifest["spec"]["containers"][0]

    assert container["command"][:2] == ["/bin/bash", "-c"]
    script = container["command"][2]
    assert "--data-parallel-multi-port-external-lb" in script
    assert "--tensor-parallel-size=4" in script
    assert "--port=8100" in script
    assert "vllm-router" in script
    assert "--worker-urls http://localhost:8100 http://localhost:8101" in script
    assert container["ports"] == [
        {"name": "http1", "containerPort": 8080, "protocol": "TCP"}
    ]
    assert container["readinessProbe"]["tcpSocket"]["port"] == 8080


def test_build_servingruntime_split_router_launches_independent_tp_groups() -> None:
    manifest = build_servingruntime(
        deployment_name="test-model",
        namespace="test-namespace",
        model_id="org/model",
        serving_image="vllm/vllm-openai:test",
        engine="vllm",
        engine_args={
            "tensor-parallel-size": 4,
            "data-parallel-size": 2,
            "data-parallel-multi-port-external-lb": True,
        },
        engine_port=8100,
        storage_source="hf",
        gpu_count=8,
        router_config={
            "enabled": True,
            "worker_mode": "split",
            "port": 8080,
        },
    )
    script = manifest["spec"]["containers"][0]["command"][2]

    assert "CUDA_VISIBLE_DEVICES=0,1,2,3" in script
    assert "CUDA_VISIBLE_DEVICES=4,5,6,7" in script
    assert "--port=8100" in script
    assert "--port=8101" in script
    assert "--data-parallel-size=2" not in script
    assert "--data-parallel-multi-port-external-lb" not in script
    assert "vllm-router" in script


def test_build_servingruntime_without_router_keeps_engine_container() -> None:
    manifest = _build_runtime(router=False)
    container = manifest["spec"]["containers"][0]

    assert container["command"][0] == "python3"
    assert container["ports"] == [{"containerPort": 8100, "protocol": "TCP"}]
    assert "readinessProbe" not in container
