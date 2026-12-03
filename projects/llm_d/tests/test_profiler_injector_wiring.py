"""Tests for the llm_d profiler injector lifecycle wiring."""

from __future__ import annotations

from pathlib import Path

import pytest

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import test_phase

PROJECT_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"


@pytest.fixture(autouse=True)
def _reset_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    env.init()
    core_config.project = None
    # Module state: injector usage must not leak between tests.
    monkeypatch.setattr(test_phase, "_injector_deployed_by_this_run", False)
    monkeypatch.setattr(test_phase, "_injector_namespaces", [])
    yield
    core_config.project = None


def _init_project_config() -> None:
    core_config.init(PROJECT_ORCHESTRATION_DIR, apply_cluster_config=False)


def test_profiler_config_keys_exist() -> None:
    _init_project_config()

    assert core_config.project.get_config("profiler.teardown_after_run") is False
    assert core_config.project.get_config("profiler.injector_labels") == {
        "app.kubernetes.io/managed-by": "forge",
        "forge.openshift.io/project": "llm_d",
    }


def test_ci_post_cleanup_does_not_call_the_teardown() -> None:
    """The finalizers are the single teardown path: post_cleanup runs in a
    separate pod and cannot know whether this run deployed the injector,
    so it must not call the teardown (it would bypass the deployed-by-this-run
    guard)."""
    from projects.llm_d.orchestration import ci

    assert callable(test_phase.teardown_profiler_injector_if_configured)
    source = Path(ci.__file__).read_text()
    assert "teardown_profiler_injector_if_configured" not in source


def test_deploy_if_enabled_passes_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.enabled", True)
    captured = {}

    def fake_deploy(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr("projects.kserve.toolbox.deploy_profiler_injector.main.run", fake_deploy)
    monkeypatch.setattr(test_phase, "_injector_already_deployed", lambda: False)
    test_phase.deploy_profiler_injector_if_enabled("ns-target")

    assert captured["namespace"] == "ns-target"
    assert captured["labels"] == core_config.project.get_config("profiler.injector_labels")
    assert captured["profiling_ranges"] == core_config.project.get_config("profiler.ranges")
    # The usage is recorded for the end-of-phase teardown.
    assert test_phase._injector_deployed_by_this_run is True
    assert test_phase._injector_namespaces == ["ns-target"]


def test_deploy_skipped_when_profiler_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()

    def fail_deploy(**_kwargs):
        raise AssertionError("deploy must not run when profiler.enabled is false")

    monkeypatch.setattr("projects.kserve.toolbox.deploy_profiler_injector.main.run", fail_deploy)
    test_phase.deploy_profiler_injector_if_enabled("ns-target")


def test_teardown_skipped_when_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()

    def fail_teardown(**_kwargs):
        raise AssertionError("teardown must not run when teardown_after_run is false")

    monkeypatch.setattr(
        "projects.kserve.toolbox.teardown_profiler_injector.main.run", fail_teardown
    )
    test_phase.teardown_profiler_injector_if_configured("ns-target", deployed_by_this_run=True)


def test_teardown_skipped_when_not_deployed_by_this_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that reused a pre-existing injector must not remove it."""
    _init_project_config()
    core_config.project.set_config("profiler.teardown_after_run", True)

    def fail_teardown(**_kwargs):
        raise AssertionError("teardown must not run when the injector was not deployed by this run")

    monkeypatch.setattr(
        "projects.kserve.toolbox.teardown_profiler_injector.main.run", fail_teardown
    )
    test_phase.teardown_profiler_injector_if_configured("ns-target", deployed_by_this_run=False)


def test_teardown_runs_when_configured_and_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()
    core_config.project.set_config("profiler.teardown_after_run", True)

    captured = {}

    def fake_teardown(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        "projects.kserve.toolbox.teardown_profiler_injector.main.run", fake_teardown
    )
    test_phase.teardown_profiler_injector_if_configured("ns-target", deployed_by_this_run=True)

    assert captured["namespace"] == "ns-target"
    assert captured["labels"] == core_config.project.get_config("profiler.injector_labels")


def test_teardown_after_all_tests_removes_every_namespace_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-run_spec: every target namespace gets its ConfigMap removed, and
    the shared injector resources are removed once (idempotently)."""
    _init_project_config()
    core_config.project.set_config("profiler.teardown_after_run", True)

    test_phase._record_injector_usage("ns-a", deployed_by_this_run=True)
    test_phase._record_injector_usage("ns-b", deployed_by_this_run=False)

    torn_down = []

    def fake_teardown(**kwargs):
        torn_down.append(kwargs["namespace"])

    monkeypatch.setattr(
        "projects.kserve.toolbox.teardown_profiler_injector.main.run", fake_teardown
    )
    test_phase.teardown_profiler_injector_after_all_tests()

    assert sorted(torn_down) == ["ns-a", "ns-b"]


def test_teardown_after_all_tests_skipped_when_not_deployed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that only reused a pre-existing injector must not remove it."""
    _init_project_config()
    core_config.project.set_config("profiler.teardown_after_run", True)

    test_phase._record_injector_usage("ns-a", deployed_by_this_run=False)

    def fail_teardown(**_kwargs):
        raise AssertionError("teardown must not run when the injector was not deployed")

    monkeypatch.setattr(
        "projects.kserve.toolbox.teardown_profiler_injector.main.run", fail_teardown
    )
    test_phase.teardown_profiler_injector_after_all_tests()


def test_teardown_wiring_runs_after_all_run_specs() -> None:
    """Guard against wiring drift: the teardown runs from the test-phase
    entrypoints (run/run_all_tests), after every run_spec — not from the
    per-test finalizers, which with several run_specs would remove the
    shared injector between specs."""
    source = Path(test_phase.__file__).read_text()

    # The per-test finalizer wrapper is gone entirely.
    assert "_teardown_profiler_injector" not in source

    # Both entrypoints tear down in a finally block.
    assert source.count("teardown_profiler_injector_after_all_tests()") >= 3
    assert callable(test_phase.teardown_profiler_injector_after_all_tests)
