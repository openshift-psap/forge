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
    calls = {"failure_agent": 0, "exception_agent": 0, "last_exit_record": None}

    # Pin the hard kill-switch off so the decorator logic below stays covered
    # whatever the shipped value of AGENTS_HARD_DISABLED is.
    monkeypatch.setattr(failure_review, "AGENTS_HARD_DISABLED", False)
    monkeypatch.setattr(failure_review, "_is_agentic_dependencies_available", lambda: True)
    monkeypatch.setattr(
        failure_review,
        "_get_agentic_config",
        lambda: SimpleNamespace(agentic_enabled=True, failure_review_enabled=True),
    )

    def _record_failure_agent(exit_record=None):
        calls["failure_agent"] += 1
        calls["last_exit_record"] = exit_record

    def _record_exception_agent(e, exit_record=None):
        calls["exception_agent"] += 1
        calls["last_exit_record"] = exit_record

    monkeypatch.setattr(failure_review, "_run_agent_and_log_results", _record_failure_agent)
    monkeypatch.setattr(failure_review, "_try_run_agent_on_exception", _record_exception_agent)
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

    def _record_failure_agent(exit_record=None):
        calls["failure_agent"] += 1

    def _record_exception_agent(e, exit_record=None):
        calls["exception_agent"] += 1

    monkeypatch.setattr(failure_review, "_run_agent_and_log_results", _record_failure_agent)
    monkeypatch.setattr(failure_review, "_try_run_agent_on_exception", _record_exception_agent)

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


def test_failure_passes_exit_record(agent_calls):
    """A failing (exit_code, ExitCategory, reason) tuple is handed to the agent
    as classification context, mirroring ci._run_ci_function."""

    @failure_review.agent_review_on_failure
    def phase():
        return (1, ExitCategory.TEST_FAILURE, "benchmark result below threshold")

    phase()

    assert agent_calls["last_exit_record"] == {
        "return_code": 1,
        "category": "test_failure",
        "reason": "benchmark result below threshold",
    }


def test_scalar_failure_exit_record_is_unclassified(agent_calls):
    """A non-zero scalar return carries no classification: the agent receives
    an INTERNAL_ERROR record."""

    @failure_review.agent_review_on_failure
    def phase():
        return 3

    phase()

    record = agent_calls["last_exit_record"]
    assert record["return_code"] == 3
    assert record["category"] == "internal_error"
    assert "without classification" in record["reason"]


def test_exception_exit_record_from_ci_error(agent_calls):
    """A CIError exception carries its category into the exit record."""

    from projects.core.library.ci import CIError

    @failure_review.agent_review_on_failure
    def phase():
        raise CIError("cluster is not reachable", ExitCategory.INFRA_FAILURE)

    with pytest.raises(CIError, match="cluster is not reachable"):
        phase()

    assert agent_calls["last_exit_record"] == {
        "return_code": 1,
        "category": "infra_failure",
        "reason": "cluster is not reachable",
    }


def test_exception_exit_record_unclassified(agent_calls):
    """A non-CIError exception is unclassified: INTERNAL_ERROR."""

    @failure_review.agent_review_on_failure
    def phase():
        raise RuntimeError("phase crashed")

    with pytest.raises(RuntimeError, match="phase crashed"):
        phase()

    assert agent_calls["last_exit_record"] == {
        "return_code": 1,
        "category": "internal_error",
        "reason": "phase crashed",
    }


def _stub_prognosis(monkeypatch, prognosis):
    monkeypatch.setattr(
        failure_review, "_run_agent_and_log_results", lambda exit_record=None: prognosis
    )


def test_internal_error_reclassified_permanent(agent_calls, monkeypatch):
    """An unclassified failure with a permanent prognosis is reclassified, so
    the notifications and exit status carry the agent classification."""

    _stub_prognosis(monkeypatch, {"verdict": "permanent", "justification": "deterministic"})

    @failure_review.agent_review_on_failure
    def phase():
        return (1, ExitCategory.INTERNAL_ERROR, "unclassified boom")

    assert phase() == (1, ExitCategory.AGENT_PERMANENT_FAILURE, "unclassified boom")


def test_internal_error_reclassified_flake(agent_calls, monkeypatch):
    _stub_prognosis(monkeypatch, {"verdict": "flake", "justification": "transient"})

    @failure_review.agent_review_on_failure
    def phase():
        return (1, ExitCategory.INTERNAL_ERROR, "unclassified boom")

    assert phase() == (1, ExitCategory.AGENT_FLAKE_FAILURE, "unclassified boom")


def test_scalar_failure_reclassified(agent_calls, monkeypatch):
    """A scalar non-zero return is unclassified: it is reclassified too, with
    the synthesized reason."""
    _stub_prognosis(monkeypatch, {"verdict": "permanent", "justification": "deterministic"})

    @failure_review.agent_review_on_failure
    def phase():
        return 1

    return_code, category, reason = phase()
    assert return_code == 1
    assert category == ExitCategory.AGENT_PERMANENT_FAILURE
    assert "without classification" in reason


def test_indeterminate_prognosis_keeps_category(agent_calls, monkeypatch):
    """An indeterminate verdict is not a reclassification."""
    _stub_prognosis(monkeypatch, {"verdict": "indeterminate", "justification": "unclear"})

    @failure_review.agent_review_on_failure
    def phase():
        return (1, ExitCategory.INTERNAL_ERROR, "unclassified boom")

    assert phase() == (1, ExitCategory.INTERNAL_ERROR, "unclassified boom")


def test_classified_category_not_overridden(agent_calls, monkeypatch):
    """Categories the phase raised deliberately are trusted over the agent's
    opinion: only internal_error is reclassified."""
    _stub_prognosis(monkeypatch, {"verdict": "flake", "justification": "flaky test"})

    @failure_review.agent_review_on_failure
    def phase():
        return (1, ExitCategory.TEST_FAILURE, "benchmark failed")

    assert phase() == (1, ExitCategory.TEST_FAILURE, "benchmark failed")


def test_exception_path_saves_agent_classification(agent_calls, monkeypatch):
    """On the exception path the exit record cannot be transformed in place —
    the classification is saved as a record before the exception propagates
    (ExitStatus.primary is the first record)."""

    saved = []
    monkeypatch.setattr(
        failure_review.ci_lib,
        "save_exit_status",
        lambda return_code, category, reason=None: saved.append((return_code, category, reason)),
    )
    monkeypatch.setattr(
        failure_review,
        "_try_run_agent_on_exception",
        lambda e, exit_record=None: {"verdict": "flake", "justification": "transient"},
    )

    @failure_review.agent_review_on_failure
    def phase():
        raise RuntimeError("phase crashed")

    with pytest.raises(RuntimeError, match="phase crashed"):
        phase()

    assert saved == [(1, ExitCategory.AGENT_FLAKE_FAILURE, "phase crashed")]


def test_exception_path_without_prognosis_saves_nothing(agent_calls, monkeypatch):
    saved = []
    monkeypatch.setattr(
        failure_review.ci_lib,
        "save_exit_status",
        lambda return_code, category, reason=None: saved.append((return_code, category, reason)),
    )
    # The agent_calls fixture stubs _try_run_agent_on_exception to return None

    @failure_review.agent_review_on_failure
    def phase():
        raise RuntimeError("phase crashed")

    with pytest.raises(RuntimeError, match="phase crashed"):
        phase()

    assert saved == []


def test_prepare_agent_llm_initializes_vault_on_demand(monkeypatch):
    """An early failure (e.g. the CI group callback failing on a bad preset,
    before the phase vault init) leaves the vault manager uninitialized:
    _prepare_agent_llm initializes the models vault on demand and retries."""
    calls = {"load": 0, "init": 0}

    def fake_load_model_config(vault_name, content_name):
        calls["load"] += 1
        if calls["load"] == 1:
            raise RuntimeError("VaultManager not initialized. Call vault.init() first.")
        return {"default": {"model_id": "some-model", "model_api": "openai"}}

    monkeypatch.setattr(failure_review, "AGENTS_HARD_DISABLED", False)
    monkeypatch.setattr(failure_review, "_is_agentic_dependencies_available", lambda: True)
    monkeypatch.setattr(failure_review, "load_model_config", fake_load_model_config)
    monkeypatch.setattr(
        failure_review, "create_llm_client", lambda model_config, max_tokens=None: object()
    )

    def fake_vault_init(vaults=None):
        calls["init"] += 1
        assert vaults == ["models-vault"]

    monkeypatch.setattr(failure_review.vault, "init", fake_vault_init)

    llm, disable_reason = failure_review._prepare_agent_llm(
        model_key="default", vault_name="models-vault", vault_content="agent-models.yaml"
    )

    assert disable_reason is None
    assert llm is not None
    assert calls == {"load": 2, "init": 1}


def test_create_llm_client_max_tokens():
    """The max_tokens budget takes, in order: the explicit argument (the
    project's agentic_review.max_tokens), the vault model config, then a
    conservative default — 4096 silently truncated model outputs to nothing
    on large prompts."""
    pytest.importorskip("langchain_openai")
    from projects.core.agentic_review.review.models import create_llm_client

    base_config = {"model_api": "https://example", "model_id": "some-model", "user_key": "k"}

    llm = create_llm_client({**base_config, "max_tokens": 1234})
    assert llm.max_tokens == 1234

    llm = create_llm_client(dict(base_config))
    assert llm.max_tokens == 16384


def test_prepare_agent_llm_threads_max_tokens(monkeypatch):
    """The project's agentic_review.max_tokens reaches the LLM client."""
    monkeypatch.setattr(failure_review, "AGENTS_HARD_DISABLED", False)
    monkeypatch.setattr(failure_review, "_is_agentic_dependencies_available", lambda: True)
    monkeypatch.setattr(failure_review, "config", SimpleNamespace(project="not-none"))
    monkeypatch.setattr(
        failure_review,
        "_get_agentic_config",
        lambda: SimpleNamespace(
            agentic_enabled=True,
            failure_review_enabled=True,
            model_key="default",
            vault_name="models-vault",
            vault_content="agent-models.yaml",
            max_tokens=2048,
        ),
    )
    monkeypatch.setattr(
        failure_review,
        "load_model_config",
        lambda vault_name, content_name: {"default": {"model_id": "m", "model_api": "a"}},
    )
    created = {}

    def fake_create_llm_client(model_config, max_tokens=None):
        created["max_tokens"] = max_tokens
        return object()

    monkeypatch.setattr(failure_review, "create_llm_client", fake_create_llm_client)

    _llm, disable_reason = failure_review._prepare_agent_llm()

    assert disable_reason is None
    assert created["max_tokens"] == 2048


def test_read_requested_files_basename_fallback(tmp_path):
    """Queries often request bare file names while the files live in a
    metadata subdirectory: the reader falls back to a filename search over
    the artifact tree."""
    base_dir = tmp_path / "artifacts"
    metadata_dir = base_dir / "000__ci_metadata"
    metadata_dir.mkdir(parents=True)
    (metadata_dir / "variable_overrides.yaml").write_text("overrides: true")
    (base_dir / "config.yaml").write_text("config: true")

    contents, paths = failure_review._read_requested_files(
        base_dir, base_dir, ["variable_overrides.yaml", "config.yaml", "missing.yaml"]
    )

    assert contents["variable_overrides.yaml"] == "overrides: true"
    assert "000__ci_metadata" in paths["variable_overrides.yaml"]
    assert contents["config.yaml"] == "config: true"
    assert contents["missing.yaml"].startswith("FILE NOT FOUND:")
