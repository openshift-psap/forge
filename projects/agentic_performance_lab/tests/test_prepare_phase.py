"""Tests for the single admin-foundation prepare phase."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from projects.agentic_performance_lab.orchestration import ci, prepare_phase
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
        "images": {"platform": {}},
        "resources": {"gateway": {}, "agent_sandbox_controller": {}},
        "sandbox": {"workspace": {"size": "2Gi"}},
    }


@pytest.mark.parametrize("review_sha256", [None, "b" * 64], ids=["auto-apply", "reviewed"])
def test_prepare_applies_only_admin_foundation_and_writes_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, review_sha256: str | None
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    configuration = _configuration()
    allow_auto_apply = review_sha256 is None
    configuration["deployment"]["allow_auto_apply"] = allow_auto_apply
    values = {**configuration, "target": target}
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject(values))
    installation_id = "aharush-tandem-lab01"
    controller_namespace = f"{installation_id}-controller"
    gateway_namespace = f"{installation_id}-os"
    controller_name = f"{installation_id}-agent-sandbox-controller"
    files = {
        key: str(tmp_path / key)
        for key in (
            "controller_install",
            "foundation_namespaces",
            "patched_gateway_chart",
            "gateway_values",
            "gateway_operator_values",
            "gateway_post_renderer",
            "openshell_workspace_chart",
            "workspace_values",
            "run_namespace",
            "gateway_client_config",
            "runtime_workloads",
        )
    }
    report = {
        "status": "INSTALLING",
        "installation_id": installation_id,
        "review_sha256": "review-hash",
        "infrastructure_namespaces": {
            "controller": controller_namespace,
            "gateway": gateway_namespace,
            "run": f"{installation_id}-run",
        },
        "workspace_release": f"{installation_id}-workspace",
        "gateway_client_config": {
            "sandbox_client_tls_secret": f"{installation_id}-sandbox-client-tls",
        },
        "diff_files": files,
        "source": {"git_commit": "a" * 40, "working_tree_clean": True},
    }
    verified = {"controller": {"ready_replicas": 1}, "gateway": {"ready_replicas": 1}}
    steps = []

    def fake_plan(**kwargs):
        in_progress = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
        assert in_progress["status"] == "INSTALLING"
        steps.append("plan")
        return report

    with (
        patch.object(prepare_phase.plan_foundation, "run", side_effect=fake_plan) as plan,
        patch.object(
            prepare_phase.install_controller,
            "run",
            side_effect=lambda **_: steps.append("controller"),
        ) as controller,
        patch.object(
            prepare_phase.create_gateway_namespace,
            "run",
            side_effect=lambda **_: steps.append("namespace"),
        ) as namespace,
        patch.object(
            prepare_phase.install_gateway, "run", side_effect=lambda **_: steps.append("gateway")
        ) as gateway,
        patch.object(
            prepare_phase.configure_gateway_auth,
            "run",
            side_effect=lambda **_: steps.append("gateway-auth-setup"),
        ) as gateway_auth,
        patch.object(
            prepare_phase.verify_foundation,
            "run",
            side_effect=lambda **_: steps.append("verify") or verified,
        ) as verify,
        patch.object(
            prepare_phase.verify_gateway_auth,
            "run",
            side_effect=lambda **_: steps.append("gateway-auth") or {"status": "AUTHENTICATED"},
        ) as verify_gateway_auth,
        patch.object(
            prepare_phase.create_run_namespace,
            "run",
            side_effect=lambda **_: steps.append("run-namespace"),
        ) as run_namespace,
        patch.object(
            prepare_phase.install_workspace,
            "run",
            side_effect=lambda **_: steps.append("workspace"),
        ) as install_workspace,
        patch.object(
            prepare_phase.ensure_workspace,
            "run",
            side_effect=lambda **_: steps.append("ensure-workspace"),
        ) as ensure_workspace,
        patch.object(
            prepare_phase.ensure_sandbox_gateway_ca,
            "run",
            side_effect=lambda **_: steps.append("sandbox-gateway-ca")
            or {"status": "SANDBOX_GATEWAY_CA_READY"},
        ) as ensure_sandbox_gateway_ca,
        patch.object(
            prepare_phase.create_backend_sandbox,
            "run",
            side_effect=lambda **_: steps.append("backend-sandbox"),
        ) as create_backend,
        patch.object(
            prepare_phase.verify_backend_sandbox,
            "run",
            side_effect=lambda **_: steps.append("verify-backend") or {"phase": "READY"},
        ) as verify_backend,
    ):
        assert prepare_phase.run(review_sha256=review_sha256) == 0

    assert steps == [
        "plan",
        "controller",
        "namespace",
        "run-namespace",
        "gateway",
        "gateway-auth-setup",
        "verify",
        "gateway-auth",
        "workspace",
        "ensure-workspace",
        "sandbox-gateway-ca",
        "backend-sandbox",
        "verify-backend",
    ]
    for command in (
        plan,
        controller,
        namespace,
        gateway,
        gateway_auth,
        verify,
        verify_gateway_auth,
        run_namespace,
        install_workspace,
        ensure_workspace,
        ensure_sandbox_gateway_ca,
        create_backend,
        verify_backend,
    ):
        arguments = command.call_args.kwargs
        assert arguments["kubeconfig"] == Path(target["kubeconfig"])
        assert arguments["target_context"] == target["context"]
        assert arguments["expected_api_server"] == target["expected_api_server"]
    for command in (
        controller,
        namespace,
        gateway,
        gateway_auth,
        run_namespace,
        install_workspace,
    ):
        assert command.call_args.kwargs["review_sha256"] == report["review_sha256"]
        assert command.call_args.kwargs["review_report"] == (
            tmp_path / "admin-foundation/admin-foundation-readiness.json"
        )
    for command in (
        verify_gateway_auth,
        ensure_workspace,
        ensure_sandbox_gateway_ca,
        create_backend,
        verify_backend,
    ):
        arguments = command.call_args.kwargs
        assert arguments["review_sha256"] == report["review_sha256"]
        assert arguments["install_report"] == (
            tmp_path / "admin-foundation/admin-foundation-readiness.json"
        )
    assert plan.call_args.kwargs["apply"] is True
    assert plan.call_args.kwargs["allow_auto_apply"] is allow_auto_apply
    assert plan.call_args.kwargs["review_sha256"] == review_sha256
    assert plan.call_args.kwargs["configuration"] == configuration
    assert controller.call_args.kwargs["controller_name"] == controller_name
    assert namespace.call_args.kwargs["namespace"] == gateway_namespace
    assert gateway.call_args.kwargs["chart"] == Path(files["patched_gateway_chart"])
    assert gateway_auth.call_args.kwargs["values"] == Path(files["gateway_operator_values"])
    assert verify.call_args.kwargs["gateway_namespace"] == gateway_namespace
    assert verify.call_args.kwargs["client_tls_secret_name"] == (
        f"{installation_id}-sandbox-client-tls"
    )
    assert verify_gateway_auth.call_args.kwargs["gateway_client_config"] == Path(
        files["gateway_client_config"]
    )

    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "READY_BACKEND_SANDBOX"
    assert readiness["readiness"]["controller"] == verified["controller"]
    assert readiness["readiness"]["gateway_authentication"]["status"] == "AUTHENTICATED"
    assert readiness["readiness"]["sandbox_gateway_ca"]["status"] == (
        "SANDBOX_GATEWAY_CA_READY"
    )
    assert readiness["readiness"]["backend_sandbox"]["phase"] == "READY"
    assert readiness["source"] == report["source"]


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

    with (
        patch.object(prepare_phase.plan_foundation, "run", return_value=report) as plan,
        patch.object(prepare_phase.install_controller, "run") as controller,
        patch.object(prepare_phase.create_gateway_namespace, "run") as namespace,
        patch.object(prepare_phase.install_gateway, "run") as gateway,
        patch.object(prepare_phase.configure_gateway_auth, "run") as gateway_auth,
        patch.object(prepare_phase.verify_foundation, "run") as verify,
    ):
        assert prepare_phase.run() == 0

    assert plan.call_args.kwargs["apply"] is False
    assert plan.call_args.kwargs["allow_auto_apply"] is True
    for command in (controller, namespace, gateway, gateway_auth, verify):
        command.assert_not_called()
    readiness = json.loads((tmp_path / "readiness.json").read_text(encoding="utf-8"))
    assert readiness["status"] == "REVIEW_READY"
    assert "readiness" not in readiness


def test_prepare_without_target_makes_no_cluster_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(prepare_phase.config, "project", FakeProject({"target": {}}))

    with patch.object(prepare_phase.plan_foundation, "run") as install:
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

    with patch.object(prepare_phase.plan_foundation, "run") as install:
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
        prepare_phase.plan_foundation,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd="oc", timeout=600),
    ):
        with pytest.raises(RuntimeError, match="timed out"):
            prepare_phase.run()

    readiness = json.loads(readiness_path.read_text(encoding="utf-8"))
    assert readiness["status"] == "NOT_READY"
    assert "timed out" in readiness["reason"]


def test_prepare_cli_forwards_the_review_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci, "_init", lambda _: None)
    monkeypatch.setattr(ci.ci_lib, "_is_phase_skipped", lambda _: False)
    monkeypatch.setattr(ci.ci_lib, "save_exit_status", lambda *_: None)
    digest = "c" * 64
    with patch.object(prepare_phase, "run", return_value=0) as run:
        result = CliRunner().invoke(ci.main, ["prepare", "--review-sha256", digest])
    assert result.exit_code == 0, result.output
    run.assert_called_once_with(review_sha256=digest)


@pytest.mark.parametrize("command", ["prepare", "cleanup"])
def test_cli_rejects_credentials_in_target_url_before_config_is_saved(
    command: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    args = [
        "--target-kubeconfig",
        str(tmp_path / "target.kubeconfig"),
        "--target-context",
        "explicit-target",
        "--target-api-server",
        "https://user:dummy-api-password@api.example.com:6443",
        command,
    ]
    with patch.object(ci, "_init") as initialize:
        result = CliRunner().invoke(ci.main, args)

    assert result.exit_code != 0
    assert "credential-free HTTPS URL" in result.output
    assert "dummy-api-password" not in result.output + caplog.text
    initialize.assert_not_called()


def test_prepare_failure_finalizes_both_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    target = {
        "kubeconfig": "/secure/target.kubeconfig",
        "context": "explicit-target",
        "expected_api_server": "https://api.example.com:6443",
    }
    monkeypatch.setattr(
        prepare_phase.config, "project", FakeProject({**_configuration(), "target": target})
    )
    installation_id = "aharush-tandem-lab01"
    approval_path = tmp_path / "admin-foundation" / "admin-foundation-readiness.json"
    approved = {
        "status": "INSTALLING",
        "installation_id": installation_id,
        "review_sha256": "reviewed",
        "infrastructure_namespaces": {
            "controller": f"{installation_id}-controller",
            "gateway": f"{installation_id}-os",
        },
        "diff_files": {"controller_install": str(tmp_path / "controller-install.yaml")},
    }

    def plan_foundation(**_: object) -> dict[str, Any]:
        approval_path.write_text(json.dumps(approved), encoding="utf-8")
        return approved

    with (
        patch.object(prepare_phase.plan_foundation, "run", side_effect=plan_foundation),
        patch.object(
            prepare_phase.install_controller, "run", side_effect=RuntimeError("rollout failed")
        ),
        patch.object(prepare_phase.create_gateway_namespace, "run") as namespace,
    ):
        with pytest.raises(RuntimeError, match="rollout failed"):
            prepare_phase.run()
    namespace.assert_not_called()
    for path in (tmp_path / "readiness.json", approval_path):
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["status"] == "NOT_READY"
        assert report["reason"] == "rollout failed"
    assert json.loads(approval_path.read_text())["review_sha256"] == approved["review_sha256"]
