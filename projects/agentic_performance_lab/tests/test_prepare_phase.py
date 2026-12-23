"""Tests for the single admin-foundation prepare phase."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from projects.agentic_performance_lab.orchestration import prepare_phase
from projects.core.library import env


class FakeProject:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get_config(self, key: str) -> object:
        return self.values[key]


def _configuration() -> dict[str, Any]:
    return {
        "deployment": {
            "id": "aharush-tandem-lab01",
            "cluster_scoped_install_authorized": True,
            "apply": True,
            "allow_auto_apply": True,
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
        "source": {"git_commit": "a" * 40, "working_tree_clean": True},
    }

    def fake_install(**kwargs):
        in_progress = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
        assert in_progress["status"] == "INSTALLING"
        return SimpleNamespace(report=report)

    with patch.object(
        prepare_phase, "install_admin_foundation", side_effect=fake_install
    ) as install:
        assert prepare_phase.run() == 0

    arguments = install.call_args.kwargs
    assert arguments["apply"] is True
    assert arguments["allow_auto_apply"] is True
    assert arguments["configuration"] == _configuration()
    assert arguments["kubeconfig"] == Path(target["kubeconfig"])
    assert arguments["target_context"] == target["context"]
    assert arguments["expected_api_server"] == target["expected_api_server"]

    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "READY_ADMIN_FOUNDATION"
    assert readiness["readiness"] == report["readiness"]
    assert readiness["source"] == report["source"]
    assert "authentication" in readiness["next_action"]


def test_prepare_uses_yaml_to_render_without_applying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    configuration = _configuration()
    configuration["deployment"]["apply"] = False
    values = {**configuration, "target": target}
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject(values))
    report = {
        "status": "REVIEW_READY",
        "installation_id": "aharush-tandem-lab01",
        "review_sha256": "review-hash",
        "source": {"git_commit": "a" * 40, "working_tree_clean": True},
    }

    with patch.object(
        prepare_phase,
        "install_admin_foundation",
        return_value=SimpleNamespace(report=report),
    ) as install:
        assert prepare_phase.run() == 0

    assert install.call_args.kwargs["apply"] is False
    assert install.call_args.kwargs["allow_auto_apply"] is True
    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "REVIEW_READY"
    assert "readiness" not in readiness


def test_prepare_without_target_makes_no_cluster_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject({"target": {}}))

    with patch.object(prepare_phase, "install_admin_foundation") as install:
        with pytest.raises(RuntimeError, match="explicit kubeconfig"):
            prepare_phase.run()

    install.assert_not_called()
    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"


def test_prepare_rejects_non_https_api_server_before_cluster_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    readiness_path = tmp_path / "readiness.json"
    readiness_path.write_text('{"status":"READY_ADMIN_FOUNDATION"}', encoding="utf-8")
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

    with patch.object(prepare_phase, "install_admin_foundation") as install:
        with pytest.raises(RuntimeError, match="credential-free HTTPS"):
            prepare_phase.run()

    install.assert_not_called()
    readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"
    assert "credential-free HTTPS" in readiness["reason"]


def test_prepare_marks_timeout_not_ready_instead_of_leaving_stale_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    readiness_path = tmp_path / "readiness.json"
    readiness_path.write_text('{"status":"READY_ADMIN_FOUNDATION"}', encoding="utf-8")
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    monkeypatch.setattr(
        prepare_phase.config,
        "project",
        FakeProject({**_configuration(), "target": target}),
    )

    with patch.object(
        prepare_phase,
        "install_admin_foundation",
        side_effect=subprocess.TimeoutExpired(cmd="oc", timeout=600),
    ):
        with pytest.raises(RuntimeError, match="timed out"):
            prepare_phase.run()

    readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"
    assert "timed out" in readiness["reason"]
