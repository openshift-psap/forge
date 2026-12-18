"""Tests for nightly Fournos job setup."""

import json

import yaml

import projects.core.nightly.handler as nightly_handler
from projects.core.nightly.handler import _get_forge_job_env


def test_explicit_sha_takes_precedence(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env("configured-sha", 456) == {"PULL_PULL_SHA": "configured-sha"}


def test_explicit_pr_number_takes_precedence_over_parent_sha(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")

    assert _get_forge_job_env(None, 456) == {"PULL_NUMBER": "456"}


def test_inherits_parent_resolved_sha(monkeypatch):
    monkeypatch.setenv("PULL_PULL_SHA", "parent-sha")
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env(None, None) == {"PULL_PULL_SHA": "parent-sha"}


def test_inherits_parent_pr_number_if_sha_is_unavailable(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.setenv("PULL_NUMBER", "123")

    assert _get_forge_job_env(None, None) == {"PULL_NUMBER": "123"}


def test_uses_image_commit_when_no_ref_is_configured_or_inherited(monkeypatch):
    monkeypatch.delenv("PULL_PULL_SHA", raising=False)
    monkeypatch.delenv("PULL_NUMBER", raising=False)

    assert _get_forge_job_env(None, None) == {}


def test_nightly_status_parameters_include_child_mlflow_parent_url(monkeypatch, tmp_path):
    monkeypatch.setattr(nightly_handler.env, "ARTIFACT_DIR", tmp_path)
    (tmp_path / "nightly_outcome.txt").write_text("success")

    nightly_handler._create_test_metadata(
        "0123456789abcdef",
        "mcp_gateway_version",
        {
            "run_url": "https://mlflow.example/#/experiments/17/runs/parent-run/artifacts",
            "test_experiment": "mcp-gw-cpt-ghcr",
        },
    )

    metadata_dirs = list(tmp_path.glob("*__nightly_metadata"))
    assert len(metadata_dirs) == 1
    parameters = json.loads((metadata_dirs[0] / "parameters.json").read_text())
    metadata = yaml.safe_load((metadata_dirs[0] / "__caliper_test_metadata__.yaml").read_text())
    assert parameters["outcome"] == "success"
    assert metadata["completion"] == {
        "success": True,
        "message": "The nightly child job completed successfully.",
    }
    assert parameters["mcp_gateway_version"] == "0123456789abcdef"
    assert (
        parameters["child_mlflow_run_url"]
        == "https://mlflow.example/#/experiments/17/runs/parent-run/artifacts"
    )
    assert parameters["test_experiment"] == "mcp-gw-cpt-ghcr"
