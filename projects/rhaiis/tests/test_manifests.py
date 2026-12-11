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


def _build_runtime(*, engine_args: dict, env_vars: dict) -> dict:
    return build_servingruntime(
        deployment_name="test-model",
        namespace="test-namespace",
        model_id="org/model",
        serving_image="vllm/vllm-openai:test",
        engine="vllm",
        engine_args=engine_args,
        engine_port=8080,
        storage_source="hf",
        gpu_count=1,
        env_vars=env_vars,
    )


def _container(manifest: dict) -> dict:
    return manifest["spec"]["containers"][0]


def _env_map(container: dict) -> dict:
    return {item["name"]: item.get("value") for item in container.get("env", [])}


def test_rust_frontend_drops_unsupported_uvicorn_arg_and_forwards_log_level() -> None:
    manifest = _build_runtime(
        engine_args={"uvicorn-log-level": "debug", "tensor-parallel-size": 8},
        env_vars={"VLLM_USE_RUST_FRONTEND": "1"},
    )

    args = _container(manifest)["args"]
    assert not any(arg.startswith("--uvicorn-log-level") for arg in args)
    assert not any(arg.startswith("--log-config-file") for arg in args)
    assert "--tensor-parallel-size=8" in args
    assert _env_map(_container(manifest))["RUST_LOG"] == "debug"


def test_rust_frontend_keeps_uvicorn_arg_for_python_frontend() -> None:
    manifest = _build_runtime(
        engine_args={"uvicorn-log-level": "debug"},
        env_vars={"VLLM_USE_RUST_FRONTEND": "0"},
    )

    args = _container(manifest)["args"]
    assert "--uvicorn-log-level=debug" in args
    assert "RUST_LOG" not in _env_map(_container(manifest))


def test_rust_frontend_without_uvicorn_arg_leaves_env_alone() -> None:
    manifest = _build_runtime(
        engine_args={"tensor-parallel-size": 1},
        env_vars={"VLLM_USE_RUST_FRONTEND": "true"},
    )

    assert "RUST_LOG" not in _env_map(_container(manifest))


def test_rust_frontend_maps_warning_to_tracing_warn() -> None:
    manifest = _build_runtime(
        engine_args={"uvicorn-log-level": "warning"},
        env_vars={"VLLM_USE_RUST_FRONTEND": "1"},
    )

    assert _env_map(_container(manifest))["RUST_LOG"] == "warn"
