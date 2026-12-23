"""Tests for the single admin-foundation prepare phase."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from projects.agentic_performance_lab.orchestration import prepare_phase
from projects.core.library import env


class FakeProject:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get_config(self, key: str) -> object:
        return self.values[key]


def _configuration() -> dict[str, object]:
    return {
        "deployment": {
            "id": "aharush-tandem-lab01",
            "cluster_scoped_install_authorized": True,
        },
        "gateway_auth": {"mode": "mtls"},
        "images": {"platform": {}},
        "resources": {"gateway": {}, "agent_sandbox_controller": {}},
        "sandbox": {"workspace": {"size": "2Gi"}},
    }


def test_prepare_applies_only_admin_foundation_and_writes_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    values = {**_configuration(), "target": target}
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject(values))
    report = {
        "status": "READY_ADMIN_FOUNDATION",
        "installation_id": "aharush-tandem-lab01",
        "review_sha256": "review-hash",
        "readiness": {
            "controller": {"ready_replicas": 1},
            "gateway": {"ready_replicas": 1},
        },
    }

    with patch.object(prepare_phase.bootstrap_admin, "bootstrap", return_value=report) as bootstrap:
        assert prepare_phase.run() == 0

    arguments = bootstrap.call_args.kwargs
    assert arguments["arguments"].apply is True
    assert arguments["allow_auto_apply"] is True
    assert arguments["configuration"] == _configuration()
    assert arguments["arguments"].kubeconfig == Path(target["kubeconfig"])
    assert arguments["arguments"].context == target["context"]
    assert arguments["arguments"].expected_api_server == target["expected_api_server"]

    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "READY_ADMIN_FOUNDATION"
    assert readiness["readiness"] == report["readiness"]
    assert "authentication" in readiness["next_action"]


def test_prepare_without_target_makes_no_cluster_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject({"target": {}}))

    with patch.object(prepare_phase.bootstrap_admin, "bootstrap") as bootstrap:
        with pytest.raises(RuntimeError, match="explicit kubeconfig"):
            prepare_phase.run()

    bootstrap.assert_not_called()
    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"


def test_prepare_rejects_non_https_api_server_before_cluster_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "http://api.example.com:6443",
    }
    monkeypatch.setattr(
        prepare_phase.config,
        "project",
        FakeProject({**_configuration(), "target": target}),
    )

    with patch.object(prepare_phase.bootstrap_admin, "bootstrap") as bootstrap:
        with pytest.raises(RuntimeError, match="credential-free HTTPS"):
            prepare_phase.run()

    bootstrap.assert_not_called()
