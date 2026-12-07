"""Offline coverage for the MCP Gateway job's IBM Cloud wiring."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from click.testing import CliRunner

from projects.agentic_tools import ci_base
from projects.core.ci_entrypoint.fournos import process_fjob_environment
from projects.ibmcloud_cluster.orchestration import ci as ibmcloud
from projects.ibmcloud_cluster.toolbox.public import CREATE_VAULT_FILES
from projects.mcp_gateway.orchestration.ci import main

WORKFLOWS = Path(__file__).resolve().parents[3] / "fournos/gitops/base/workflows"


def test_ci_app_registers_the_shared_ibmcloud_commands(tmp_path, monkeypatch):
    resolver = Mock(wraps=ci_base.create_fournos_resolve_entrypoint)
    monkeypatch.setattr(ci_base, "create_fournos_resolve_entrypoint", resolver)
    cli = ci_base.CIApp(
        project_name="another_workload",
        description="Test workload",
        config_dir=tmp_path,
        phases={},
    ).build()

    assert cli.commands["ibmcloud-create"] is ibmcloud.create
    assert cli.commands["ibmcloud-destroy"] is ibmcloud.destroy

    resolve_spec = resolver.call_args.kwargs["spec_resolver_func"]
    ibm_resolver = Mock()
    monkeypatch.setattr(ci_base, "resolve_ibmcloud_spec", ibm_resolver)
    resolve_spec({"pipeline": "forge-full"})
    ibm_resolver.assert_not_called()
    cloud_spec = {"pipeline": ibmcloud.PIPELINE}
    resolve_spec(cloud_spec)
    ibm_resolver.assert_called_once_with(cloud_spec)


def test_regular_workload_uses_the_default_config_initializer(tmp_path, monkeypatch):
    monkeypatch.setattr(ci_base.env, "init", Mock())
    monkeypatch.setattr(ci_base.run, "init", Mock())
    monkeypatch.setattr(ci_base.run, "register_signal_callback", Mock())
    monkeypatch.setenv("FORGE_USE_WORKSPACE_KUBECONFIG", "false")
    monkeypatch.setenv("KUBECONFIG", "/task/kubeconfig")
    process_fjob_environment(
        {"env": {"KUBECONFIG": "/assigned/kubeconfig", "FORGE_USE_WORKSPACE_KUBECONFIG": "true"}}
    )
    config_init = Mock()
    monkeypatch.setattr(ci_base.config, "init", config_init)
    app = ci_base.CIApp(
        project_name="mcp_gateway", description="Test workload", config_dir=tmp_path, phases={}
    )

    app.init("prepare")

    config_init.assert_called_once_with(tmp_path)
    assert os.environ["KUBECONFIG"] == "/assigned/kubeconfig"
    assert os.environ["FORGE_USE_WORKSPACE_KUBECONFIG"] == "false"


def test_pipeline_uses_mcp_gateway_commands_and_private_kubeconfig():
    path = WORKFLOWS / "pipeline-cloud-cluster.yaml"
    pipeline = yaml.safe_load(path.read_text())
    assert pipeline["metadata"]["name"] == ibmcloud.PIPELINE
    kustomization = yaml.safe_load((WORKFLOWS / "kustomization.yaml").read_text())
    assert path.name in kustomization["resources"]

    tasks = pipeline["spec"]["tasks"]
    assert [task["name"] for task in tasks] == [
        "00-ibmcloud-create",
        "01-prepare",
        "02-preflight",
        "03-test",
    ]
    assert [task["runAfter"] for task in tasks[1:]] == [
        ["00-ibmcloud-create"],
        ["01-prepare"],
        ["02-preflight"],
    ]
    assert all("when" not in task for task in tasks)
    finalizers = pipeline["spec"]["finally"]
    assert [task["name"] for task in finalizers] == ["04-destroy-cluster", "05-export-artifacts"]
    for name in ("ibmcloud-create", "ibmcloud-destroy"):
        assert main.commands[name] is ibmcloud.main.commands[name]
    expected_phases = [
        "ibmcloud-create",
        "prepare",
        "preflight",
        "test",
        "ibmcloud-destroy",
        "export-artifacts",
    ]
    expected_internal = ["internal", *(["internal/ibmcloud/target"] * 3), "internal", None]
    for task, phase, private_path in zip(
        tasks + finalizers, expected_phases, expected_internal, strict=True
    ):
        assert task["taskRef"]["name"] == "forge-step"
        params = {param["name"]: param["value"] for param in task["params"]}
        assert params["job-step"] == phase
        assert phase in main.commands
        paths = {workspace["name"]: workspace["subPath"] for workspace in task["workspaces"]}
        expected_paths = ["public", private_path] if private_path else ["public"]
        assert paths["artifacts"] == "public"
        assert sorted(paths.values()) == sorted(expected_paths)


def test_resolver_adds_ibm_vault_only_for_provisioned_pipeline():
    spec = {"pipeline": "forge-full", "secretRefs": ["workload-vault"]}
    ibmcloud.resolve_spec(spec)
    assert spec["secretRefs"] == ["workload-vault"]

    spec["pipeline"] = ibmcloud.PIPELINE
    with pytest.raises(ValueError, match="clusterless: true"):
        ibmcloud.resolve_spec(spec)
    spec["clusterless"] = True
    ibmcloud.resolve_spec(spec)
    ibmcloud.resolve_spec(spec)
    assert spec["secretRefs"] == ["workload-vault", "ibmcloud-ipi"]


def test_create_hands_off_private_kubeconfig_and_workload_uses_it(tmp_path, monkeypatch, caplog):
    credential_marker = "test-only-private-kubeconfig-content"
    public = tmp_path / "public"
    public.mkdir()
    internal = tmp_path / "internal"
    internal.mkdir()
    phase_env = SimpleNamespace(
        FORGE_SHARED_DIR=internal,
        ARTIFACT_DIR=public,
        init=Mock(),
        running_inside_fournos=lambda: True,
    )
    monkeypatch.setattr(ibmcloud, "env", phase_env)
    monkeypatch.setattr(ci_base, "env", phase_env)
    monkeypatch.setenv("FJOB_NAME", "mcp-gateway-ibmcloud-smoke")
    monkeypatch.setenv("KUBECONFIG", "hub")
    config_dir = Path(__file__).resolve().parents[1] / "orchestration/config.d"
    settings = yaml.safe_load((config_dir / "ibmcloud.yaml").read_text())
    settings["base_domain"] = "test.example.com"
    settings["release"]["image"] = "quay.example.com/ocp/release@sha256:" + "a" * 64
    config_values = {"ibmcloud": settings, "ci_job.owner": "owner"}
    monkeypatch.setattr(
        ibmcloud.config,
        "project",
        SimpleNamespace(get_config=lambda key, default=None, **_: config_values.get(key, default)),
    )
    monkeypatch.setattr(ibmcloud.vault, "init", Mock())
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    for filename in CREATE_VAULT_FILES:
        (vault_dir / filename).write_text("test credential")
    monkeypatch.setattr(
        ibmcloud.vault,
        "get_vault_content_path",
        Mock(return_value=vault_dir / "ibmcloud-api-key"),
    )

    def create_ibmcloud(*, state_dir, vault_dir, settings_file_path, job_name, job_owner):
        assert job_name == "mcp-gateway-ibmcloud-smoke"
        assert job_owner == "owner"
        assert (
            yaml.safe_load(Path(settings_file_path).read_text())["base_domain"]
            == "test.example.com"
        )
        assert Path(vault_dir) == tmp_path / "vault"
        installer_kubeconfig = Path(state_dir) / "install/installer/auth/kubeconfig"
        installer_kubeconfig.parent.mkdir(parents=True)
        installer_kubeconfig.write_text(credential_marker)
        return {"status": "created"}

    monkeypatch.setattr(ibmcloud, "create_ibmcloud", create_ibmcloud)
    monkeypatch.setattr(ibmcloud, "wait_cluster_ready", Mock())
    monkeypatch.setattr(ibmcloud, "capture_cluster_state", Mock())
    monkeypatch.setattr(ci_base.run, "init", Mock())
    monkeypatch.setattr(ci_base.run, "register_signal_callback", Mock())
    config_init = Mock()
    monkeypatch.setattr(ci_base.config, "init", config_init)
    monkeypatch.setattr(ibmcloud.ci_lib, "save_exit_status", Mock())
    result = CliRunner().invoke(main, ["ibmcloud-create"])
    assert result.exit_code == 0, result.output
    assert credential_marker not in result.output
    assert os.environ["KUBECONFIG"] == "hub"
    assert config_init.call_args.kwargs == {"apply_cluster_config": False}
    ibmcloud.vault.init.assert_called_once_with(mandatory_vaults=[ibmcloud.IBM_CLOUD_VAULT])
    assert list(public.iterdir()) == [public / "ibmcloud-status.json"]
    target = internal / "ibmcloud/target"
    kubeconfig = target / "kubeconfig"
    assert kubeconfig.read_text() == credential_marker
    assert kubeconfig.stat().st_mode & 0o777 == 0o600

    monkeypatch.setenv("FORGE_USE_WORKSPACE_KUBECONFIG", "true")
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.setenv("CLUSTERLESS_MODE", "false")
    process_fjob_environment({"env": {"KUBECONFIG": "/wrong/config", "CLUSTERLESS_MODE": "true"}})

    def check_prepare_kubeconfig(_config_dir):
        assert os.environ["KUBECONFIG"] == str(kubeconfig)

    config_init.side_effect = check_prepare_kubeconfig
    prepare = Mock(return_value=0)
    monkeypatch.setattr(ci_base, "_import_function", Mock(return_value=prepare))
    result = CliRunner().invoke(main, ["prepare"])
    assert result.exit_code == 0, result.output
    prepare.assert_called_once_with()
    assert os.environ["KUBECONFIG"] == str(kubeconfig)
    assert os.environ["CLUSTERLESS_MODE"] == "false"
    assert credential_marker not in result.output

    config_init.reset_mock()
    config_init.side_effect = ValueError("Invalid job overrides")
    destroy = Mock(return_value={"status": "destroyed"})
    monkeypatch.setattr(ibmcloud, "destroy_cloud_cluster", destroy)
    result = CliRunner().invoke(main, ["ibmcloud-destroy"])
    assert result.exit_code == 0, result.output
    config_init.assert_not_called()
    destroy.assert_called_once_with(internal / "ibmcloud")

    assert credential_marker not in caplog.text
    assert all(
        credential_marker.encode() not in path.read_bytes()
        for path in public.rglob("*")
        if path.is_file()
    )


def test_create_rejects_a_workspace_inside_public_artifacts(tmp_path, monkeypatch):
    public = tmp_path / "public"
    monkeypatch.setenv("ARTIFACT_BASE_DIR", str(public))
    monkeypatch.setattr(ibmcloud, "env", SimpleNamespace(FORGE_SHARED_DIR=public))

    with pytest.raises(ValueError, match="outside the public artifact directory"):
        ibmcloud.create_cluster()

    assert not public.exists()
