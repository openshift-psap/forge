"""Tests for the rhaiis-parity warning verdict in the llm_d test phase.

Soft failures recorded as *-failed notification files (e.g. the profiler
phase) must fail the run — red — without discarding its results: the
post-processing outcome stays a success and the dashboard CSV is still
synced. A hard test failure keeps the previous behavior: no dashboard sync.
"""

import pytest

from projects.core.library import ci as ci_lib
from projects.core.library import env
from projects.llm_d.orchestration import ci as llm_d_ci
from projects.llm_d.orchestration import test_phase


def _raw_test_function():
    """Resolve the undecorated test() under the click/CI decorator chain.

    safe_ci_entrypoint sys.exit()s and agent_review_on_failure triggers the
    failure agent; the verdict logic itself is the raw function underneath.
    """
    func = llm_d_ci.test.callback
    while hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    return func


@pytest.fixture
def ci_env(tmp_path, monkeypatch):
    # BASE_ARTIFACT_DIR is immutable after the first env.init() in a session,
    # which would leak notifications between tests: point it at a fresh dir.
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", tmp_path / "artifacts")


def _patch_flow(monkeypatch, run_all_tests_exit_code):
    """Stub out everything around the verdict logic; capture the decisions."""
    monkeypatch.setattr(llm_d_ci, "trigger_config_review_for_ci", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        test_phase, "run_all_tests", lambda stop_on_error=False: run_all_tests_exit_code
    )

    outcomes = []

    def fake_postprocess(base_dir, test_outcome=None):
        outcomes.append(test_outcome)
        return {"success": True}

    monkeypatch.setattr(llm_d_ci, "run_postprocess_after_test", fake_postprocess)

    syncs = []
    monkeypatch.setattr(llm_d_ci, "_sync_dashboard_csv", lambda: syncs.append(True))
    monkeypatch.setattr(llm_d_ci.dashboard_csv, "is_enabled", lambda: True)

    return outcomes, syncs


def test_warning_free_run_stays_green(ci_env, monkeypatch):
    outcomes, syncs = _patch_flow(monkeypatch, 0)

    result = _raw_test_function()(None)

    assert result == (0, ci_lib.ExitCategory.SUCCESS, "")
    assert len(syncs) == 1
    assert outcomes[0].phase == "SUCCESS"


def test_warning_only_run_fails_red_but_keeps_data(ci_env, monkeypatch):
    outcomes, syncs = _patch_flow(monkeypatch, 0)
    ci_lib.add_notification_file("profiler-failed", "Profiler phase failed")

    result = _raw_test_function()(None)

    # Red, with the rhaiis-style warning summary as the reason.
    assert result[0] == 1
    assert result[1] == ci_lib.ExitCategory.TEST_FAILURE
    assert result[2] == "Test completed with 1 warning(s): profiler-failed"
    # The data pipeline treats the run as valid: SUCCESS outcome, still synced.
    assert outcomes[0].phase == "SUCCESS"
    assert "1 warning(s)" in outcomes[0].message
    assert len(syncs) == 1


def test_hard_failure_dominates_and_blocks_sync(ci_env, monkeypatch):
    outcomes, syncs = _patch_flow(monkeypatch, 1)
    ci_lib.add_notification_file("profiler-failed", "Profiler phase failed")

    result = _raw_test_function()(None)

    assert result[0] == 1
    assert result[1] == ci_lib.ExitCategory.TEST_FAILURE
    assert result[2] == "Tests completed with exit code 1"
    assert outcomes[0].phase == "FAILED"
    assert len(syncs) == 0
