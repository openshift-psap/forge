#!/usr/bin/env python3
"""Validation tests for CPU accelerator configuration.

Run with:
    PYTHONPATH=$PWD python projects/rhaiis/orchestration/test_cpu_config.py
"""

from __future__ import annotations

import sys

from projects.rhaiis.orchestration import runtime_config
from projects.rhaiis.orchestration.manifests import _build_resources


def _set(key: str, value) -> None:
    from projects.core.library import config

    config.project.set_config(key, value)


def test_vanilla_image_selection() -> None:
    _set("rhaiis.accelerator", "cpu")
    _set("rhaiis.cpu_flavor", "vanilla")
    image = runtime_config.get_serving_image("cpu")
    assert "vllm-openai-cpu" in image or "vanilla" in image, f"Expected vanilla image, got: {image}"
    print(f"  vanilla image: {image}  OK")


def test_rhaiis_image_selection() -> None:
    _set("rhaiis.accelerator", "cpu")
    _set("rhaiis.cpu_flavor", "rhaiis")
    image = runtime_config.get_serving_image("cpu")
    assert "rhaii" in image or "rhel9" in image, f"Expected RHAIIS image, got: {image}"
    print(f"  rhaiis image:  {image}  OK")


def test_ld_preload_only_on_rhaiis() -> None:
    _set("rhaiis.accelerator", "cpu")

    _set("rhaiis.cpu_flavor", "rhaiis")
    model = {"hf_model_id": "test/model"}
    env = runtime_config.merge_env_vars("cpu", model)
    assert "LD_PRELOAD" in env, "Expected LD_PRELOAD in rhaiis env vars"

    _set("rhaiis.cpu_flavor", "vanilla")
    env = runtime_config.merge_env_vars("cpu", model)
    assert "LD_PRELOAD" not in env, "LD_PRELOAD must not appear for vanilla flavor"
    print("  LD_PRELOAD flavor isolation  OK")


def test_tinyllama_max_model_len() -> None:
    _set("rhaiis.accelerator", "cpu")
    engine_args = runtime_config.get_engine_args("vllm")
    model = runtime_config.get_model("tinyllama-cpu")
    workload = runtime_config.get_workload("cpu-smoke")
    merged = runtime_config.merge_engine_args(engine_args, model, workload, "vllm")
    assert merged.get("max-model-len") == 2048, (
        f"tinyllama-cpu max-model-len should be 2048, got {merged.get('max-model-len')}"
    )
    print(f"  tinyllama max-model-len={merged['max-model-len']}  OK")


def test_memory_request_for_cpu() -> None:
    assert runtime_config.memory_request_for_cpu("8") == "32Gi"
    assert runtime_config.memory_request_for_cpu("16") == "64Gi"
    assert runtime_config.memory_request_for_cpu("32") == "128Gi"
    # The preset's memory is a floor: an 8-core cell must not shrink a 64 GiB preset.
    assert runtime_config.memory_request_for_cpu("8", floor="64Gi") == "64Gi"
    assert runtime_config.memory_request_for_cpu("32", floor="64Gi") == "128Gi"
    assert runtime_config.memory_request_for_cpu("4", floor="65536Mi") == "64Gi"
    assert runtime_config.memory_request_for_cpu("4", floor="64000000000") == "60Gi"
    print("  memory_request_for_cpu  OK")


def test_cpu_engine_args_exclude_gpu_defaults() -> None:
    _set("rhaiis.accelerator", "cpu")
    engine_args = runtime_config.get_engine_args("vllm")
    assert "gpu-memory-utilization" not in engine_args, (
        f"GPU-only args must not bleed into CPU engine args: {engine_args}"
    )
    assert "trust-remote-code" not in engine_args, (
        f"trust-remote-code must come from model config only: {engine_args}"
    )

    from projects.core.library import config

    gpu_engine_args = dict(config.project.get_config("rhaiis.engines.vllm.args"))
    gpu_engine_args["tensor-parallel-size"] = 2
    _set("rhaiis.engines.vllm.args", gpu_engine_args)
    engine_args = runtime_config.get_engine_args("vllm")
    assert engine_args.get("tensor-parallel-size") == 2, (
        f"CLI tensor-parallel override should apply, got {engine_args}"
    )
    assert "gpu-memory-utilization" not in engine_args, (
        f"GPU-only args must not bleed into CPU engine args: {engine_args}"
    )
    print(f"  cpu engine args isolation  OK  {engine_args}")


def test_cpu_workload_keys_exist() -> None:
    required_keys = ["cpu-smoke", "cpu-balanced", "cpu-decode-heavy", "cpu-prefill-heavy"]
    for key in required_keys:
        wl = runtime_config.get_workload(key)
        assert "data" in wl, f"{key}: missing 'data'"
        assert "rates" in wl, f"{key}: missing 'rates'"
        assert "max_seconds" in wl, f"{key}: missing 'max_seconds'"
        assert isinstance(wl["rates"], list) and wl["rates"], (
            f"{key}: 'rates' must be non-empty list"
        )
    print(f"  cpu workload keys exist: {required_keys}  OK")


def test_cpu_build_resources() -> None:
    manifest_resources = _build_resources(
        accelerator="cpu",
        gpu_count=0,
        cpu_request="8",
        memory_request="64Gi",
        engine="vllm",
    )
    assert manifest_resources["requests"]["cpu"] == "8"
    assert manifest_resources["limits"]["cpu"] == "8"
    resources = _build_resources(
        accelerator="cpu",
        gpu_count=0,
        cpu_request="16",
        memory_request="64Gi",
        engine="vllm",
    )
    limits = resources.get("limits", {})
    requests = resources.get("requests", {})
    assert limits.get("cpu") == "16", f"cpu limit wrong: {limits}"
    assert limits.get("memory") == "64Gi", f"memory limit wrong: {limits}"
    assert requests.get("cpu") == "16", f"cpu request wrong: {requests}"
    assert requests.get("memory") == "64Gi", f"memory request wrong: {requests}"
    assert "nvidia.com/gpu" not in limits, "GPU key must not appear in CPU resources"
    assert "amd.com/gpu" not in limits, "GPU key must not appear in CPU resources"


def test_omp_threads_from_cpu_request() -> None:
    env_vars = runtime_config.apply_cpu_omp_threads(
        {"VLLM_CPU_KVCACHE_SPACE": "10"}, {"cpu_request": "8"}
    )
    assert env_vars["OMP_NUM_THREADS"] == "8"
    assert env_vars["VLLM_CPU_KVCACHE_SPACE"] == "10"


def test_omp_threads_explicit_env_wins() -> None:
    env_vars = runtime_config.apply_cpu_omp_threads({"OMP_NUM_THREADS": "16"}, {"cpu_request": "8"})
    assert env_vars["OMP_NUM_THREADS"] == "16"


def test_omp_threads_default_and_invalid_request() -> None:
    env_vars = runtime_config.apply_cpu_omp_threads({}, {})
    assert env_vars["OMP_NUM_THREADS"] == "4"
    assert "OMP_NUM_THREADS" not in runtime_config.apply_cpu_omp_threads(
        {}, {"cpu_request": "auto"}
    )


def test_exit_code_normalizes_caliper_tuple() -> None:
    from projects.core.library.ci import ExitCategory
    from projects.rhaiis.orchestration.cli import _exit_code

    # Caliper warnings-only postprocess returns a tuple; the numeric code wins.
    assert _exit_code((0, ExitCategory.SUCCESS, "")) == 0
    assert _exit_code((1, ExitCategory.INTERNAL_ERROR, "boom")) == 1
    assert _exit_code(0) == 0
    assert _exit_code(None) == 0
    print("  exit code normalization  OK")


def test_hf_vault_is_optional() -> None:
    mandatory = runtime_config.get_mandatory_vaults()
    optional = runtime_config.get_optional_vaults()
    assert "psap-forge-hf" in optional, f"hf vault must be optional, got: {optional}"
    assert "psap-forge-hf" not in mandatory, (
        f"hf vault must not be mandatory (a pre-provisioned Secret needs no vault, "
        f"and Fournos rejects refs to missing hub vaults): {mandatory}"
    )
    assert not set(mandatory) & set(optional), "a vault cannot be both mandatory and optional"

    rhaiis_image, vanilla_image = runtime_config.get_cpu_images()
    assert rhaiis_image and vanilla_image, "CPU images must be configured"
    print("  optional hf vault + cpu images  OK")


if __name__ == "__main__":
    runtime_config.init()
    failures: list[str] = []
    tests = [
        test_vanilla_image_selection,
        test_rhaiis_image_selection,
        test_ld_preload_only_on_rhaiis,
        test_tinyllama_max_model_len,
        test_memory_request_for_cpu,
        test_cpu_engine_args_exclude_gpu_defaults,
        test_cpu_workload_keys_exist,
        test_cpu_build_resources,
        test_omp_threads_from_cpu_request,
        test_omp_threads_explicit_env_wins,
        test_omp_threads_default_and_invalid_request,
        test_exit_code_normalizes_caliper_tuple,
        test_hf_vault_is_optional,
    ]
    for t in tests:
        print(f"Running {t.__name__}…")
        try:
            t()
        except Exception as exc:
            print(f"  FAIL: {exc}")
            failures.append(t.__name__)

    if failures:
        print(f"\nFAILED: {failures}")
        sys.exit(1)
    print("\nAll CPU config tests passed.")
