"""Tests for the RHAIIS Fournos hardware request resolver."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from projects.core.library import config as core_config

_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"


def _load_ci_module():
    """Load orchestration/ci.py without polluting sys.path for other tests."""
    module_name = "_rhaiis_orchestration_ci_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    orch = str(_ORCHESTRATION_DIR)
    added = orch not in sys.path
    if added:
        sys.path.insert(0, orch)
    try:
        spec = importlib.util.spec_from_file_location(module_name, _ORCHESTRATION_DIR / "ci.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        if added and orch in sys.path:
            sys.path.remove(orch)


ci = _load_ci_module()


@pytest.fixture
def resolver_env(monkeypatch):
    """Stub the runtime config so the resolver can run without a cluster.

    ``configure`` returns a dict recording the arguments the resolver passes
    to the engine-args merge, so tests can assert which workload it selected.
    """

    def configure(
        tp_size=1,
        replicas=1,
        gpu_type="h200",
        workload=None,
        workload_key="wl-default",
        workload_keys=None,
        merge_result=None,
    ):
        captured = {}
        workload = workload if workload is not None else {}
        merge_result = (
            merge_result if merge_result is not None else {"tensor-parallel-size": tp_size}
        )

        def get_workload(key):
            captured["workload_key"] = key
            return workload

        def merge_engine_args(engine_defaults, model, merged_workload, engine):
            captured["workload"] = merged_workload
            captured["engine_defaults"] = engine_defaults
            return merge_result

        def get_config(key, default=None):
            if key == "tests.rhaiis.workload_keys":
                return workload_keys if workload_keys is not None else []
            if key == "tests.rhaiis.workload_key":
                return workload_key
            return default if default is not None else {}

        monkeypatch.setattr(ci.test_rhaiis, "init", lambda: None)
        monkeypatch.setattr(ci.runtime_config, "get_test_model_key", lambda: "model")
        monkeypatch.setattr(ci.runtime_config, "get_model", lambda key: {})
        monkeypatch.setattr(ci.runtime_config, "get_engine", lambda: "vllm")
        monkeypatch.setattr(ci.runtime_config, "get_engine_args", lambda engine: {})
        monkeypatch.setattr(ci.runtime_config, "get_workload", get_workload)
        monkeypatch.setattr(ci.runtime_config, "merge_engine_args", merge_engine_args)
        monkeypatch.setattr(ci.runtime_config, "get_deploy_config", lambda: {"replicas": replicas})
        monkeypatch.setattr(ci.runtime_config, "get_accelerator", lambda: "h200")
        monkeypatch.setattr(ci.runtime_config, "get_gpu_type", lambda accelerator: gpu_type)
        monkeypatch.setattr(
            core_config,
            "project",
            types.SimpleNamespace(get_config=get_config),
        )
        return captured

    return configure


def test_infers_gpu_type_aggregate_count_and_replica_shape(resolver_env):
    resolver_env(tp_size=4, replicas=3)

    hardware = ci.resolve_hardware_request({})

    assert hardware == {
        "gpuCount": 12,
        "gpuType": "h200",
        "replicas": 3,
        "gpusPerReplica": 4,
    }


def test_keeps_explicit_hardware_and_adds_shape(resolver_env):
    resolver_env(tp_size=4, replicas=2)

    hardware = ci.resolve_hardware_request({"gpuType": "a100", "gpuCount": 8})

    assert hardware["gpuType"] == "a100"
    assert hardware["gpuCount"] == 8
    assert hardware["replicas"] == 2
    assert hardware["gpusPerReplica"] == 4


def test_explicit_shape_is_not_overwritten_and_updates_gpu_count(resolver_env):
    resolver_env(tp_size=4, replicas=2)

    hardware = ci.resolve_hardware_request({"replicas": 5, "gpusPerReplica": 1})

    assert hardware["replicas"] == 5
    assert hardware["gpusPerReplica"] == 1
    assert hardware["gpuCount"] == 5


def test_defaults_to_one_replica_and_one_gpu(resolver_env):
    resolver_env()

    hardware = ci.resolve_hardware_request({})

    assert hardware["replicas"] == 1
    assert hardware["gpusPerReplica"] == 1
    assert hardware["gpuCount"] == 1


def test_unknown_gpu_type_returns_empty_without_mutating_input(resolver_env):
    resolver_env(tp_size=4, replicas=2, gpu_type=None)
    original: dict = {}

    assert ci.resolve_hardware_request(original) == {}
    assert original == {}


def test_merges_the_workload_the_test_phase_deploys(resolver_env):
    workload = {"vllm_args": {"tensor-parallel-size": 8}}
    captured = resolver_env(
        tp_size=4,
        workload=workload,
        merge_result={"tensor-parallel-size": 8},
    )

    hardware = ci.resolve_hardware_request({})

    # The deployment merges the first selected workload; the resolver must
    # report the same TP size or the shape check validates the wrong pod.
    assert captured["workload"] == workload
    assert hardware["gpusPerReplica"] == 8
    assert hardware["gpuCount"] == 8


def test_prefers_the_first_configured_workload_key(resolver_env):
    captured = resolver_env(workload_keys=["wl-b", "wl-c"])

    ci.resolve_hardware_request({})

    assert captured["workload_key"] == "wl-b"


def test_handles_list_valued_test_workload_key(resolver_env):
    captured = resolver_env(workload_key=["profile1", "profile4"])

    ci.resolve_hardware_request({})

    assert captured["workload_key"] == "profile1"


def test_defaults_to_the_configured_test_workload(resolver_env):
    captured = resolver_env()

    ci.resolve_hardware_request({})

    assert captured["workload_key"] == "wl-default"


def test_zero_replicas_without_pinned_hardware_returns_empty(resolver_env):
    resolver_env(tp_size=4, replicas=0)
    original: dict = {}

    assert ci.resolve_hardware_request(original) == {}
    assert original == {}


def test_zero_replicas_preserves_explicit_pinned_hardware(resolver_env):
    resolver_env(tp_size=4, replicas=0)

    hardware = ci.resolve_hardware_request({"gpuType": "h200", "gpuCount": 4})

    assert hardware == {
        "gpuType": "h200",
        "gpuCount": 4,
        "replicas": 0,
        "gpusPerReplica": 4,
    }
