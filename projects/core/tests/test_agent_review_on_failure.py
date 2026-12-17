"""Tests for the agent_review_on_failure decorator.

Covers the return-value normalization: CI phase functions may return None, 0,
or a (exit_code, ExitCategory, reason) tuple — see
projects/core/library/ci.py:_run_ci_function. The decorator must only trigger
the failure agent for actual failures.
"""

from types import SimpleNamespace

import pytest

from projects.core.agentic_review import failure_review
from projects.core.library.ci import ExitCategory


@pytest.fixture
def agent_calls(monkeypatch):
    """Bypass dependency/config gating and record agent invocations."""
    calls = {"failure_agent": 0, "exception_agent": 0}

    # Pin the hard kill-switch off so the decorator logic below stays covered
    # whatever the shipped value of AGENTS_HARD_DISABLED is.
    monkeypatch.setattr(failure_review, "AGENTS_HARD_DISABLED", False)
    monkeypatch.setattr(failure_review, "_is_agentic_dependencies_available", lambda: True)
    monkeypatch.setattr(
        failure_review,
        "_get_agentic_config",
        lambda: SimpleNamespace(agentic_enabled=True, failure_review_enabled=True),
    )
    monkeypatch.setattr(
        failure_review,
        "_run_agent_and_log_results",
        lambda: calls.__setitem__("failure_agent", calls["failure_agent"] + 1),
    )
    monkeypatch.setattr(
        failure_review,
        "_try_run_agent_on_exception",
        lambda e: calls.__setitem__("exception_agent", calls["exception_agent"] + 1),
    )
    return calls


@pytest.mark.parametrize(
    "return_value",
    [
        (0, ExitCategory.SUCCESS, None),
        (0, ExitCategory.SUCCESS, ""),
        (0, ExitCategory.WARNING, "non-fatal notification warning"),
        (0, ExitCategory.SKIPPED, "phase skipped"),
        0,
        None,
    ],
)
def test_success_does_not_trigger_agent(agent_calls, return_value):
    @failure_review.agent_review_on_failure
    def phase():
        return return_value

    assert phase() == return_value
    assert agent_calls["failure_agent"] == 0
    assert agent_calls["exception_agent"] == 0


@pytest.mark.parametrize(
    "return_value",
    [
        (1, ExitCategory.TEST_FAILURE, "boom"),
        (1, ExitCategory.INFRA_FAILURE, "cluster down"),
        (1, ExitCategory.INTERNAL_ERROR, "unexpected return value"),
        1,
    ],
)
def test_failure_triggers_agent(agent_calls, return_value):
    @failure_review.agent_review_on_failure
    def phase():
        return return_value

    assert phase() == return_value
    assert agent_calls["failure_agent"] == 1
    assert agent_calls["exception_agent"] == 0


def test_exception_triggers_agent_and_reraises(agent_calls):
    @failure_review.agent_review_on_failure
    def phase():
        raise RuntimeError("phase crashed")

    with pytest.raises(RuntimeError, match="phase crashed"):
        phase()

    assert agent_calls["failure_agent"] == 0
    assert agent_calls["exception_agent"] == 1


def test_hard_disabled_suppresses_agent(monkeypatch):
    """With the hard kill-switch on, the decorator is a pass-through and never
    triggers any agent, whatever the config says."""
    calls = {"failure_agent": 0, "exception_agent": 0}

    monkeypatch.setattr(failure_review, "AGENTS_HARD_DISABLED", True)
    monkeypatch.setattr(failure_review, "_is_agentic_dependencies_available", lambda: True)
    monkeypatch.setattr(
        failure_review,
        "_get_agentic_config",
        lambda: SimpleNamespace(agentic_enabled=True, failure_review_enabled=True),
    )
    monkeypatch.setattr(
        failure_review,
        "_run_agent_and_log_results",
        lambda: calls.__setitem__("failure_agent", calls["failure_agent"] + 1),
    )
    monkeypatch.setattr(
        failure_review,
        "_try_run_agent_on_exception",
        lambda e: calls.__setitem__("exception_agent", calls["exception_agent"] + 1),
    )

    @failure_review.agent_review_on_failure
    def failing_phase():
        return 1

    @failure_review.agent_review_on_failure
    def crashing_phase():
        raise RuntimeError("phase crashed")

    assert failing_phase() == 1
    assert calls["failure_agent"] == 0

    with pytest.raises(RuntimeError, match="phase crashed"):
        crashing_phase()
    assert calls["exception_agent"] == 0
