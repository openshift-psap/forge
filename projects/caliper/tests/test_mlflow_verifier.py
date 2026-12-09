"""Tests for the configurable nightly MLflow verifier."""

from types import SimpleNamespace

import mlflow
import pytest

from projects.caliper.orchestration.mlflow_verifier import CaliperMLflowVerifier


def _verifier(*, strip_prefix="sha-", missing_experiment_is_empty=False):
    verifier = object.__new__(CaliperMLflowVerifier)
    verifier.experiment = "nightly-test"
    verifier.version_parameter = "mcp_gateway_version"
    verifier.strip_prefix = strip_prefix
    verifier.missing_experiment_is_empty = missing_experiment_is_empty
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


def test_mlflow_connection_errors_remain_fatal(monkeypatch):
    def fail_to_connect(_name):
        raise ConnectionError("unreachable")

    client = SimpleNamespace(get_experiment_by_name=fail_to_connect)
    _patch_client(monkeypatch, client)

    with pytest.raises(ConnectionError, match="unreachable"):
        _verifier(missing_experiment_is_empty=True)._query_latest_run()
