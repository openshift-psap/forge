"""Tests for the ag_praxis benchmark execution plumbing into the guidellm toolbox."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_validated_replica_count_valid() -> None:
    from projects.ag_praxis.orchestration import test_phase

    assert test_phase._validated_replica_count({"replica_count": 4}) == 4


def test_validated_replica_count_none_raises() -> None:
    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="replica_count"):
        test_phase._validated_replica_count({"replica_count": None})


def test_validated_replica_count_missing_raises() -> None:
    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="replica_count"):
        test_phase._validated_replica_count({})


def test_validated_replica_count_zero_raises() -> None:
    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="replica_count"):
        test_phase._validated_replica_count({"replica_count": 0})


def test_validated_replica_count_negative_raises() -> None:
    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="replica_count"):
        test_phase._validated_replica_count({"replica_count": -2})


def test_execute_benchmark_rejects_invalid_replica_count() -> None:
    from projects.ag_praxis.orchestration import test_phase

    benchmark = {"job_name": "guidellm", "rate": "4", "replica_count": 0}
    with pytest.raises(ValueError, match="replica_count"):
        test_phase._execute_benchmark("test-namespace", "http://endpoint", benchmark, "smoke")


def test_execute_benchmark_passes_retention_flags(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config
    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    config_values = {
        "workloads.validate_backend": False,
        "workloads.keep_full_benchmark_file": False,
        "workloads.drop_request_details": True,
    }

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(get_config=lambda key, default=None: config_values.get(key, default)),
    )

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(guidellm_main, "run", fake_run)

    benchmark = {"job_name": "guidellm", "rate": "4", "replica_count": 1}
    test_phase._execute_benchmark("test-namespace", "http://endpoint", benchmark, "smoke")

    assert captured["drop_request_details"] is True
    assert captured["keep_full_benchmark_file"] is False


def test_execute_benchmark_passes_iteration(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config
    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    config_values = {
        "workloads.validate_backend": False,
        "workloads.keep_full_benchmark_file": False,
        "workloads.drop_request_details": False,
    }
    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(get_config=lambda key, default=None: config_values.get(key, default)),
    )

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(guidellm_main, "run", fake_run)

    benchmark = {"job_name": "guidellm", "rate": "4", "replica_count": 1}
    test_phase._execute_benchmark(
        "test-namespace", "http://endpoint", benchmark, "smoke", iteration=2
    )

    assert captured["iteration"] == 2


def test_benchmark_iteration_count_valid(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                3 if key == "test.benchmark_iterations" else default
            )
        ),
    )

    assert test_phase._benchmark_iteration_count() == 3


@pytest.mark.parametrize("value", [0, -1, 1.5, "3", None])
def test_benchmark_iteration_count_invalid(monkeypatch, value) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                value if key == "test.benchmark_iterations" else default
            )
        ),
    )

    with pytest.raises(ValueError, match="benchmark_iterations"):
        test_phase._benchmark_iteration_count()


def _patch_run_guidellm_env(monkeypatch, config_values):
    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(get_config=lambda key, default=None: config_values.get(key, default)),
    )
    return test_phase


def test_run_guidellm_runs_level_outer_iteration_inner(monkeypatch) -> None:
    test_phase = _patch_run_guidellm_env(
        monkeypatch,
        {
            "test.run_warmup": False,
            "test.payload": "default",
            "test.sweep": "smoke",
            "test.benchmark_iterations": 2,
        },
    )

    executed = []

    def fake_build_benchmark_config(payload_name, sweep_name):
        return {"job_name": "guidellm", "rate": [8, 16], "replica_count": 4, "args": {}}

    def fake_execute(test_namespace, endpoint_url, benchmark, suffix, **kwargs):
        executed.append((benchmark["rate"], suffix, kwargs.get("iteration")))

    monkeypatch.setattr(test_phase, "_build_benchmark_config", fake_build_benchmark_config)
    monkeypatch.setattr(test_phase, "_execute_benchmark", fake_execute)

    test_phase._run_guidellm("test-namespace", "http://endpoint")

    assert executed == [
        (2, "default_smoke_rate4x2_iter1", 1),
        (2, "default_smoke_rate4x2_iter2", 2),
        (4, "default_smoke_rate4x4_iter1", 1),
        (4, "default_smoke_rate4x4_iter2", 2),
    ]


def test_run_guidellm_single_iteration_keeps_today_suffix(monkeypatch) -> None:
    test_phase = _patch_run_guidellm_env(
        monkeypatch,
        {
            "test.run_warmup": False,
            "test.payload": "default",
            "test.sweep": "smoke",
            "test.benchmark_iterations": 1,
        },
    )

    executed = []

    def fake_build_benchmark_config(payload_name, sweep_name):
        return {"job_name": "guidellm", "rate": [8, 16], "replica_count": 4, "args": {}}

    def fake_execute(test_namespace, endpoint_url, benchmark, suffix, **kwargs):
        executed.append((benchmark["rate"], suffix, kwargs.get("iteration")))

    monkeypatch.setattr(test_phase, "_build_benchmark_config", fake_build_benchmark_config)
    monkeypatch.setattr(test_phase, "_execute_benchmark", fake_execute)

    test_phase._run_guidellm("test-namespace", "http://endpoint")

    assert executed == [
        (2, "default_smoke_rate4x2", 1),
        (4, "default_smoke_rate4x4", 1),
    ]
