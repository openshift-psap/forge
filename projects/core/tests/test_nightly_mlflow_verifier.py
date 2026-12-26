"""Tests for the configurable nightly MLflow verifier."""

from contextlib import nullcontext
from types import SimpleNamespace

import mlflow
import pytest

import projects.core.nightly.verifiers.mlflow_verifier as mlflow_verifier
from projects.core.nightly.verifiers.mlflow_verifier import CaliperMLflowVerifier


def _verifier(*, strip_prefix="sha-", missing_experiment_is_empty=False):
    verifier = object.__new__(CaliperMLflowVerifier)
    verifier.experiment = "nightly-test"
    verifier.version_parameter = "mcp_gateway_version"
    verifier.strip_prefix = strip_prefix
    verifier.missing_experiment_is_empty = missing_experiment_is_empty
    verifier.workspace = "test workspace"
    return verifier


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(mlflow.tracking, "MlflowClient", lambda: client)


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        ("sha-0123456789abcdef", "0123456789abcdef"),
        ("0123456789abcdef", "0123456789abcdef"),
        ("v1.2.3", "v1.2.3"),
    ],
)
def test_version_parameter_is_normalized_only_when_prefix_matches(monkeypatch, recorded, expected):
    run = SimpleNamespace(
        info=SimpleNamespace(run_name="nightly-run"),
        data=SimpleNamespace(params={"mcp_gateway_version": recorded}),
    )
    client = SimpleNamespace(
        get_experiment_by_name=lambda _name: SimpleNamespace(experiment_id="1"),
        search_runs=lambda **_kwargs: [run],
    )
    _patch_client(monkeypatch, client)

    assert _verifier()._query_latest_run() == expected


def test_missing_experiment_can_be_treated_as_empty_history(monkeypatch):
    client = SimpleNamespace(get_experiment_by_name=lambda _name: None)
    _patch_client(monkeypatch, client)

    assert _verifier(missing_experiment_is_empty=True)._query_latest_run() is None


def test_missing_experiment_remains_fatal_by_default(monkeypatch):
    client = SimpleNamespace(get_experiment_by_name=lambda _name: None)
    _patch_client(monkeypatch, client)

    with pytest.raises(ValueError, match="not found"):
        _verifier()._query_latest_run()


def test_required_params_filters_mlflow_search_runs(monkeypatch):
    captured = {}
    run = SimpleNamespace(
        info=SimpleNamespace(run_name="nightly-run"),
        data=SimpleNamespace(params={"vllm_version": "vLLM-0.35.0", "outcome": "success"}),
    )

    def fake_search_runs(**kwargs):
        captured.update(kwargs)
        return [run]

    client = SimpleNamespace(
        get_experiment_by_name=lambda _name: SimpleNamespace(experiment_id="42"),
        search_runs=fake_search_runs,
    )
    _patch_client(monkeypatch, client)

    verifier = _verifier(strip_prefix="")
    verifier.version_parameter = "vllm_version"
    verifier.required_params = {"outcome": "success"}

    assert verifier._query_latest_run() == "vLLM-0.35.0"
    assert captured["filter_string"] == "params.`outcome` = 'success'"


def test_required_params_preserves_apostrophes_and_backslashes(monkeypatch):
    from mlflow.utils.search_utils import SearchUtils

    captured = {}
    run = SimpleNamespace(
        info=SimpleNamespace(run_name="nightly-run"),
        data=SimpleNamespace(params={"vllm_version": "vLLM-0.35.0"}),
    )

    def fake_search_runs(**kwargs):
        captured.update(kwargs)
        return [run]

    client = SimpleNamespace(
        get_experiment_by_name=lambda _name: SimpleNamespace(experiment_id="42"),
        search_runs=fake_search_runs,
    )
    _patch_client(monkeypatch, client)

    verifier = _verifier(strip_prefix="")
    verifier.version_parameter = "vllm_version"
    verifier.required_params = {"owner": "O'Reilly", "path": r"a\b"}

    assert verifier._query_latest_run() == "vLLM-0.35.0"
    parsed = SearchUtils.parse_search_filter(captured["filter_string"])
    assert {item["key"]: item["value"] for item in parsed} == {
        "owner": "O'Reilly",
        "path": r"a\b",
    }


def test_required_params_rejects_mixed_quotes():
    from projects.core.nightly.verifiers.mlflow_verifier import _quote_mlflow_literal

    with pytest.raises(ValueError, match="single and double quotes"):
        _quote_mlflow_literal("""both'and"quotes""")


def test_mlflow_connection_errors_remain_fatal(monkeypatch):
    def fail_to_connect(_name):
        raise ConnectionError("unreachable")

    client = SimpleNamespace(get_experiment_by_name=fail_to_connect)
    _patch_client(monkeypatch, client)

    with pytest.raises(ConnectionError, match="unreachable"):
        _verifier(missing_experiment_is_empty=True)._query_latest_run()


def test_exhausted_retries_raise_without_the_raw_exception_chained(monkeypatch):
    """The final RuntimeError must not chain the raw MLflow exception.

    Callers log the failure with logger.exception, which prints the chained
    traceback; the raw exception may embed the vault-provided connection
    details. Only the exception class may travel to the final error.
    """

    raw_secret = "https://user:sekret-token@mlflow.internal"

    def fail_to_connect(_name):
        raise ConnectionError(f"cannot reach {raw_secret}")

    client = SimpleNamespace(get_experiment_by_name=fail_to_connect)
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(mlflow_verifier.time, "sleep", lambda _s: None)

    verifier = _verifier(missing_experiment_is_empty=True)
    verifier._load_connection = lambda: {}
    monkeypatch.setattr(
        mlflow_verifier, "mlflow_tracking_context", lambda *_a, **_kw: nullcontext()
    )

    with pytest.raises(RuntimeError, match="failed after 3 attempts") as exc_info:
        verifier.get_last_tested_version()

    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__
    assert "sekret-token" not in str(exc_info.value)
    assert "ConnectionError" in str(exc_info.value)


def test_get_job_run_metadata_returns_parent_for_nested_runs(monkeypatch):
    parent = SimpleNamespace(
        info=SimpleNamespace(run_id="parent-run", experiment_id="17", run_name="child-job"),
        data=SimpleNamespace(tags={}),
    )
    nested_child = SimpleNamespace(
        info=SimpleNamespace(run_id="nested-run", experiment_id="17", run_name="test-run"),
        data=SimpleNamespace(tags={"mlflow.parentRunId": "parent-run"}),
    )

    def search_runs(**kwargs):
        assert kwargs["filter_string"] == "tags.fjob.name = 'child-job'"
        return [nested_child, parent]

    client = SimpleNamespace(
        get_experiment_by_name=lambda _name: SimpleNamespace(
            experiment_id="17", name="mcp-gw-cpt-ghcr"
        ),
        search_runs=search_runs,
    )
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        mlflow_verifier, "mlflow_tracking_context", lambda *_a, **_kw: nullcontext()
    )

    verifier = _verifier()
    verifier._load_connection = lambda: {"tracking_uri": "https://mlflow.example"}

    assert verifier.get_job_run_metadata("child-job") == {
        "run_url": "https://mlflow.example#/experiments/17/runs/parent-run/artifacts"
        "?workspace=test%20workspace",
        "test_experiment": "mcp-gw-cpt-ghcr",
    }
