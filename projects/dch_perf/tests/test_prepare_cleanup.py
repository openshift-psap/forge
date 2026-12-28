from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.dch_perf.orchestration import prepare_dch_perf, prepare_helpers, target
from projects.dch_perf.toolbox import (
    checkout_source,
    ensure_namespace,
    install_controller,
    uninstall_controller,
)
from projects.dch_perf.toolbox.provision_database import main as provision_database_main

ROOT = Path(__file__).resolve().parents[3]


def test_target_verification_fails_closed_on_failed_oc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="failed"),
    )
    with pytest.raises(RuntimeError, match="could not verify"):
        target._verify_api_server(
            {"kubeconfig": "/private/target", "target_context": "target"}
            | {"expected_api_server": "https://api.example:6443"}
        )


def test_existing_unowned_backend_namespace_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ensure_namespace.main, "_verify_api_server", lambda *_args: None)
    monkeypatch.setattr(
        ensure_namespace.main.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"metadata": {"labels": {}}}),
            stderr="",
        ),
    )
    assert not ensure_namespace.main._ensure_namespace_standalone(
        "/private/target",
        "target",
        "https://api.example:6443",
        "perf-pg",
        "run-owner",
        False,
        tmp_path,
    )


def test_cleanup_namespace_delete_is_scoped_by_owner_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    command = Mock(
        side_effect=[
            SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"metadata": {"labels": {prepare_helpers.RUN_LABEL: "run-owner"}}}
                ),
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout="deleted", stderr=""),
        ]
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)
    prepare_helpers.delete_namespace(
        "opendatahub",
        {"kubeconfig": "/private/target", "target_context": "target"},
        "run-owner",
    )
    args = command.call_args.args[0]
    assert args[args.index("delete") + 1] == "namespace"
    assert "opendatahub" in args
    assert "-l" not in args


def test_cleanup_preserves_namespace_without_matching_owner_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    command = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"metadata": {"labels": {prepare_helpers.RUN_LABEL: "other-run"}}}),
            stderr="",
        )
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)

    prepare_helpers.delete_namespace(
        "opendatahub",
        {"kubeconfig": "/private/target", "target_context": "target"},
        "run-owner",
    )

    assert command.call_count == 1


def test_database_secret_cleanup_only_deletes_current_run_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    monkeypatch.setattr(prepare_helpers, "_oc_base", lambda _cluster: ["oc"])
    command = Mock(
        side_effect=[
            SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"metadata": {"labels": {prepare_helpers.RUN_LABEL: "run-owner"}}}
                ),
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout="deleted", stderr=""),
        ]
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)

    prepare_helpers.delete_owned_database_secret(
        "opendatahub", {"expected_api_server": "https://api.example"}, "run-owner"
    )

    assert command.call_count == 2
    assert command.call_args_list[1].args[0][1:4] == ["delete", "secret", "dch-database-config"]


def test_database_provision_keeps_generated_password_out_of_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    installer = source / "hack" / "install-postgresql.sh"
    installer.parent.mkdir(parents=True)
    installer.write_text("#!/usr/bin/env bash\n")
    captured: dict[str, str] = {}

    def fake_run(command, **kwargs):
        if command[0] == "oc" and "config" in command:
            return SimpleNamespace(returncode=0, stdout="https://api.example:6443", stderr="")
        if command[0] == "oc" and "get" in command:
            return SimpleNamespace(returncode=1, stdout="", stderr="secret not found")
        if command[0] == "kubectl":
            return SimpleNamespace(returncode=0, stdout="admin\n", stderr="")
        if command[0] == "bash":
            assert "--password-file" in command
            password_file = Path(command[command.index("--password-file") + 1])
            assert password_file.stat().st_mode & 0o777 == 0o600
            captured["password"] = password_file.read_text()
            assert captured["password"] not in " ".join(command)
            assert "DCH_PG_PASSWORD" not in kwargs["env"]
            return SimpleNamespace(returncode=0, stdout="installed", stderr="")
        if "apply" in command:
            captured["manifest"] = kwargs["input"]
            return SimpleNamespace(returncode=0, stdout="secret created", stderr="")
        raise AssertionError(f"unexpected command category: {command[0]}")

    monkeypatch.setattr(provision_database_main.subprocess, "run", fake_run)
    assert provision_database_main._provision_database(
        kubeconfig="/private/target",
        target_context="admin",
        expected_api_server="https://api.example:6443",
        source_dir=str(source),
        database_namespace="perf-postgres",
        database_release="perf-postgres",
        database_user="testuser",
        database_name="testdb",
        dch_namespace="opendatahub",
        owner_run_id="run-owner",
        artifact_dir=str(tmp_path / "artifacts"),
    )
    secret = json.loads(captured["manifest"])
    assert "stringData" in secret
    artifact_text = "".join(
        path.read_text() for path in (tmp_path / "artifacts").rglob("*") if path.is_file()
    )
    assert captured["password"] not in artifact_text


def test_new_opendatahub_namespace_is_marked_for_run_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(ensure_namespace.main, "_verify_api_server", lambda *_args: None)
    monkeypatch.setattr(ensure_namespace.main, "_read_existing_namespace", lambda *_args: None)
    command = Mock(return_value=SimpleNamespace(returncode=0, stdout="created", stderr=""))
    monkeypatch.setattr(ensure_namespace.main.subprocess, "run", command)

    assert ensure_namespace.main._ensure_namespace_standalone(
        "/private/target",
        "target",
        "https://api.example:6443",
        "opendatahub",
        "run-owner",
        True,
        tmp_path,
    )
    manifest = json.loads(command.call_args.kwargs["input"])
    assert manifest["metadata"]["labels"][prepare_helpers.RUN_LABEL] == "run-owner"


def test_controller_install_records_only_new_crds_as_run_owned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chart = tmp_path / "source" / "dc-controller" / "charts"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: dc-controller\n")
    calls: list[list[str]] = []
    markers: list[dict] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "config" in command:
            return SimpleNamespace(returncode=0, stdout="https://api.example:6443", stderr="")
        if command[0] == "helm" and "status" in command:
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: release: not found")
        if "get" in command:
            return SimpleNamespace(returncode=1, stdout="", stderr="resource not found")
        if "apply" in command:
            markers.append(json.loads(kwargs["input"]))
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(install_controller.main.subprocess, "run", fake_run)
    assert install_controller.main._install_controller(
        kubeconfig="/private/target",
        target_context="target",
        expected_api_server="https://api.example:6443",
        source_dir=str(tmp_path / "source"),
        namespace="opendatahub",
        owner_run_id="run-owner",
        artifact_dir=str(tmp_path / "artifacts"),
    )

    assert len(markers) == 1
    assert markers[0]["metadata"]["labels"][prepare_helpers.RUN_LABEL] == "run-owner"
    assert set(markers[0]["data"]["owned-crds"].split(",")) == set(install_controller.main.CRDS)
    result = json.loads((tmp_path / "artifacts" / "controller-install.json").read_text())
    assert result["run_owned"] is True
    assert any(command[0] == "helm" and "install" in command for command in calls)


def test_controller_install_treats_unserved_dcs_api_as_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        install_controller.main.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Error from server (NotFound): the server could not find the requested resource",
        ),
    )
    assert not install_controller.main._resource_exists(
        ["oc"], "dataconnectservice", "default-dataconnectservice", "opendatahub"
    )


def test_dsl_task_context_counts_as_successful_toolbox_result() -> None:
    assert not prepare_dch_perf._toolbox_failed(SimpleNamespace())
    assert not prepare_dch_perf._toolbox_failed(True)
    assert not prepare_dch_perf._toolbox_failed(0)
    assert prepare_dch_perf._toolbox_failed(False)
    assert prepare_dch_perf._toolbox_failed(1)


def test_controller_cleanup_preserves_operator_with_remaining_custom_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    owner = "run-owner"
    marker = {
        "metadata": {"labels": {prepare_helpers.RUN_LABEL: owner}},
        "data": {"owned-crds": ",".join(uninstall_controller.main.CRDS)},
    }

    def fake_run(command, **_kwargs):
        if "config" in command:
            return SimpleNamespace(returncode=0, stdout="https://api.example:6443", stderr="")
        if "configmap" in command:
            return SimpleNamespace(returncode=0, stdout=json.dumps(marker), stderr="")
        if "dataconnectservices" in command:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"items": [{"metadata": {"name": "shared-dcs"}}]}),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(uninstall_controller.main.subprocess, "run", fake_run)
    assert not uninstall_controller.main._uninstall_controller(
        kubeconfig="/private/target",
        target_context="target",
        expected_api_server="https://api.example:6443",
        namespace="opendatahub",
        owner_run_id=owner,
        artifact_dir=str(tmp_path),
    )
    assert (
        json.loads((tmp_path / "controller-cleanup.json").read_text())["status"]
        == "PRESERVED_IN_USE"
    )


def test_cleanup_deletes_namespace_only_after_matching_owner_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    command = Mock(
        side_effect=[
            SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"metadata": {"labels": {prepare_helpers.RUN_LABEL: "run-owner"}}}
                ),
                stderr="",
            ),
            SimpleNamespace(returncode=0, stdout="deleted", stderr=""),
        ]
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)
    prepare_helpers.delete_namespace(
        "perf-pg",
        {"kubeconfig": "/private/target", "target_context": "target"},
        "run-owner",
    )
    args = command.call_args.args[0]
    assert "delete" in args
    assert "perf-pg" in args
    assert "-l" not in args


def test_cleanup_deletes_only_the_current_runs_dcs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    monkeypatch.setattr(prepare_helpers, "_oc_base", lambda _cluster: ["oc"])
    resource = {"metadata": {"labels": {prepare_helpers.RUN_LABEL: "run-owner"}}}
    command = Mock(
        side_effect=[
            SimpleNamespace(returncode=0, stdout=json.dumps(resource), stderr=""),
            SimpleNamespace(returncode=0, stdout="deleted", stderr=""),
        ]
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)

    prepare_helpers.delete_owned_dcs(
        "opendatahub",
        {"expected_api_server": "https://api.example"},
        "run-owner",
    )

    assert command.call_count == 2
    assert "delete" in command.call_args_list[1].args[0]
    assert "opendatahub" in command.call_args_list[1].args[0]


def test_cleanup_preserves_a_dcs_owned_by_another_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "projects.dch_perf.orchestration.target._verify_api_server", lambda _cluster: None
    )
    monkeypatch.setattr(prepare_helpers, "_oc_base", lambda _cluster: ["oc"])
    resource = {"metadata": {"labels": {prepare_helpers.RUN_LABEL: "previous-run"}}}
    command = Mock(
        return_value=SimpleNamespace(returncode=0, stdout=json.dumps(resource), stderr="")
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)

    prepare_helpers.delete_owned_dcs(
        "opendatahub",
        {"expected_api_server": "https://api.example"},
        "current-run",
    )

    command.assert_called_once()
    assert "get" in command.call_args.args[0]


def test_resolve_dcs_checks_only_the_configured_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepare_helpers, "_oc_base", lambda _cluster: ["oc"])
    resource = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    command = Mock(
        return_value=SimpleNamespace(returncode=0, stdout=json.dumps(resource), stderr="")
    )
    monkeypatch.setattr(prepare_helpers.subprocess, "run", command)

    assert (
        prepare_helpers.resolve_dcs_namespace(
            {"namespace": "opendatahub"}, {"target_context": "admin"}
        )
        == "opendatahub"
    )
    assert command.call_count == 1
    assert command.call_args.args[0][command.call_args.args[0].index("-n") + 1] == "opendatahub"


def test_cleanup_skips_pruning_an_unowned_loadgen_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    readiness = tmp_path / "readiness.json"
    report = tmp_path / "dch-foundation.json"
    monkeypatch.setattr(prepare_dch_perf, "artifact_dirs", lambda: (tmp_path, readiness, report))
    monkeypatch.setattr(prepare_dch_perf, "have_forge_config", lambda: ({}, tmp_path))
    monkeypatch.setattr(
        prepare_dch_perf, "cluster_target", lambda _cfg: {"expected_api_server": "https://api"}
    )
    monkeypatch.setattr(prepare_dch_perf, "run_id", lambda: "run-owner")
    monkeypatch.setattr(prepare_dch_perf, "delete_owned_dcs", lambda *_args: None)
    monkeypatch.setattr(prepare_dch_perf, "delete_owned_database_secret", lambda *_args: None)
    monkeypatch.setattr(uninstall_controller, "run", lambda **_kwargs: True)
    monkeypatch.setattr(prepare_dch_perf, "owned_namespaces", lambda *_args: [])
    monkeypatch.setattr(prepare_dch_perf, "delete_namespace", Mock())
    from projects.dch_perf.toolbox import prune_loadgen

    prune = Mock()
    monkeypatch.setattr(prune_loadgen, "run", prune)

    assert prepare_dch_perf.cleanup() == 0
    prune.assert_not_called()


def test_cleanup_reports_prune_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    readiness = tmp_path / "readiness.json"
    report = tmp_path / "dch-foundation.json"
    monkeypatch.setattr(
        prepare_dch_perf,
        "artifact_dirs",
        lambda: (tmp_path, readiness, report),
    )
    monkeypatch.setattr(prepare_dch_perf, "have_forge_config", lambda: ({}, tmp_path))
    monkeypatch.setattr(
        prepare_dch_perf, "cluster_target", lambda _cfg: {"expected_api_server": "https://api"}
    )
    monkeypatch.setattr(prepare_dch_perf, "run_id", lambda: "run-owner")
    monkeypatch.setattr(prepare_dch_perf, "delete_owned_dcs", lambda *_args: None)
    monkeypatch.setattr(uninstall_controller, "run", lambda **_kwargs: True)
    monkeypatch.setattr(prepare_dch_perf, "owned_namespaces", lambda *_args: ["perf-loadgen"])
    from projects.dch_perf.toolbox import prune_loadgen

    monkeypatch.setattr(prune_loadgen, "run", lambda **_kwargs: False)
    assert prepare_dch_perf.cleanup() == 1
    assert json.loads(readiness.read_text())["status"] == "CLEANUP_FAILED"


def test_prepare_preset_uses_existing_prepare_only_pipeline() -> None:
    presets = yaml.safe_load(
        (ROOT / "projects/dch_perf/orchestration/presets.d/presets.yaml").read_text()
    )
    assert presets["prepare"]["ci_job.pipeline"] == "forge-prepare-only"

    config = yaml.safe_load((ROOT / "projects/dch_perf/orchestration/config.yaml").read_text())
    mlflow = config["caliper"]["export"]["backend"]["mlflow"]
    assert mlflow["enabled"] is True
    assert mlflow["config"]["workspace"] == "aharush"
    assert mlflow["secrets"]["vault"]["name"] == "psap-forge-mlflow-export"
    assert mlflow["secrets"]["vault"]["mlflow_secret"] == "mlflow-secret.yaml"

    workflow = yaml.safe_load(
        (ROOT / "fournos/gitops/base/workflows/pipeline-prepare-only.yaml").read_text()
    )
    steps = [
        parameter["value"]
        for task in [*workflow["spec"]["tasks"], *workflow["spec"]["finally"]]
        for parameter in task["params"]
        if parameter["name"] == "job-step"
    ]
    assert steps == ["prepare", "preflight", "export-artifacts"]

    ci_source = (ROOT / "projects/dch_perf/orchestration/ci.py").read_text()
    assert "def prepare(" in ci_source
    assert "def preflight(" in ci_source
    assert "ibmcloud" not in ci_source
    assert "caliper_export_entrypoint" in ci_source
    assert "caliper_export_list_vaults" in ci_source


def test_readiness_preflight_only_calls_readiness_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        prepare_dch_perf,
        "artifact_dirs",
        lambda: (tmp_path, tmp_path / "readiness.json", tmp_path / "foundation.json"),
    )
    monkeypatch.setattr(
        prepare_dch_perf,
        "have_forge_config",
        lambda: ({"namespace": "opendatahub"}, tmp_path),
    )
    monkeypatch.setattr(
        prepare_dch_perf,
        "cluster_target",
        lambda _cfg: {
            "kubeconfig": "/private/target",
            "target_context": "target",
            "expected_api_server": "https://api.example:6443",
        },
    )
    monkeypatch.setattr(prepare_dch_perf, "resolve_dcs_namespace", lambda *_args: "opendatahub")
    from projects.dch_perf.toolbox import wait_dcs_ready

    def fake_wait_ready(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(wait_dcs_ready, "run", fake_wait_ready)

    assert prepare_dch_perf.preflight() == 0
    assert calls[0]["name"] == "default-dataconnectservice"
    assert calls[0]["timeout"] == 60
    assert calls[0]["artifact_dir"] == str(tmp_path / "preflight")


def test_source_checkout_requires_a_pinned_commit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="full 40-character"):
        checkout_source.checkout_source(
            source_repo="https://github.com/openshift-psap/data-connect-hub.git",
            source_commit="main",
            shared_dir=tmp_path / "private",
            artifact_dir=tmp_path / "artifacts",
        )
