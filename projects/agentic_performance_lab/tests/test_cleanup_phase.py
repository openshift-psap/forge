"""Tests for reverse-order admin-foundation cleanup orchestration."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from projects.agentic_performance_lab.orchestration import ci, cleanup_phase
from projects.core.library import env


class FakeProject:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get_config(self, key: str) -> object:
        return self.values[key]


def test_cleanup_runs_plan_and_teardown_in_reverse_prepare_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    install_report = tmp_path / "previous-run" / "admin-foundation-readiness.json"
    install_report.parent.mkdir()
    install_report.write_text("{}", encoding="utf-8")
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    monkeypatch.setattr(
        cleanup_phase.config,
        "project",
        FakeProject({"target": target, "deployment": {"cluster_scoped_install_authorized": True}}),
    )
    namespaces = {
        "controller": "aharush-tandem-lab01-controller",
        "gateway": "aharush-tandem-lab01-os",
    }
    plan = {
        "installation_id": "aharush-tandem-lab01",
        "infrastructure_namespaces": namespaces,
    }
    verified = {
        "status": "CLEANED_ADMIN_FOUNDATION",
        "retained_shared_crd": {"name": "sandboxes.agents.x-k8s.io", "established": True},
    }
    calls: list[str] = []

    with (
        patch.object(
            cleanup_phase.plan_cleanup,
            "run",
            side_effect=lambda **_: calls.append("plan") or plan,
        ) as plan_command,
        patch.object(
            cleanup_phase.uninstall_gateway,
            "run",
            side_effect=lambda **_: calls.append("gateway"),
        ),
        patch.object(
            cleanup_phase.delete_gateway_namespace,
            "run",
            side_effect=lambda **_: calls.append("gateway-namespace"),
        ),
        patch.object(
            cleanup_phase.uninstall_controller,
            "run",
            side_effect=lambda **_: calls.append("controller"),
        ),
        patch.object(
            cleanup_phase.verify_cleanup,
            "run",
            side_effect=lambda **_: calls.append("verify") or verified,
        ),
    ):
        assert cleanup_phase.run(install_report=install_report, review_sha256="a" * 64) == 0

    assert calls == ["plan", "gateway", "gateway-namespace", "controller", "verify"]
    root_readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert root_readiness["status"] == "CLEANED_ADMIN_FOUNDATION"
    assert root_readiness["retained_shared_crd"] == verified["retained_shared_crd"]
    assert plan_command.call_args.kwargs["output_report"] == (
        tmp_path / "admin-foundation-cleanup" / "cleanup-plan.json"
    )


def test_cleanup_rejects_missing_install_report_without_cluster_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(
        cleanup_phase.config,
        "project",
        FakeProject(
            {
                "target": {},
                "deployment": {"cluster_scoped_install_authorized": True},
            }
        ),
    )

    with patch.object(cleanup_phase.plan_cleanup, "run") as plan:
        with pytest.raises(RuntimeError, match="existing absolute path"):
            cleanup_phase.run(install_report=tmp_path / "missing.json", review_sha256="a" * 64)

    plan.assert_not_called()
    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"


def test_cleanup_requires_cluster_scope_authorization_before_toolbox_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    install_report = tmp_path / "admin-foundation-readiness.json"
    install_report.write_text("{}", encoding="utf-8")
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    monkeypatch.setattr(
        cleanup_phase.config,
        "project",
        FakeProject(
            {
                "target": target,
                "deployment": {"cluster_scoped_install_authorized": False},
            }
        ),
    )

    with patch.object(cleanup_phase.plan_cleanup, "run") as plan:
        with pytest.raises(RuntimeError, match="cluster_scoped_install_authorized"):
            cleanup_phase.run(install_report=install_report, review_sha256="a" * 64)

    plan.assert_not_called()


def test_cleanup_cli_forwards_install_report_and_review_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ci, "_init", lambda _: None)
    monkeypatch.setattr(ci.ci_lib, "_is_phase_skipped", lambda _: False)
    monkeypatch.setattr(ci.ci_lib, "save_exit_status", lambda *_: None)
    install_report = tmp_path / "install-report.json"
    install_report.write_text("{}", encoding="utf-8")
    digest = "c" * 64

    with patch.object(cleanup_phase, "run", return_value=0) as run:
        result = CliRunner().invoke(
            ci.main,
            ["cleanup", "--install-report", str(install_report), "--review-sha256", digest],
        )

    assert result.exit_code == 0, result.output
    run.assert_called_once_with(install_report=install_report.resolve(), review_sha256=digest)
