"""Offline coverage for the AG Praxis job's IBM Cloud wiring.

The forge-cloud-cluster pipeline (fournos/gitops/base/workflows) provisions an
ephemeral IBM Cloud cluster, then runs this project's prepare/preflight/test
phases against it, and destroys the cluster in `finally`. These tests check
the wiring without touching any cloud API: the shared lifecycle commands are
registered, every pipeline step maps to a registered command, the resolver
requests the ibmcloud-ipi vault only for the provisioned pipeline, and the
lifecycle phases skip the project's own vault initialization.
"""

from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from click.testing import CliRunner

from projects.ag_praxis.orchestration import ci as praxis
from projects.core.ci_entrypoint import fournos_resolve
from projects.ibmcloud_cluster.orchestration import ci as ibmcloud

WORKFLOWS = Path(__file__).resolve().parents[3] / "fournos/gitops/base/workflows"
PIPELINE_STEPS = [
    "ibmcloud-create",
    "prepare",
    "preflight",
    "test",
    "ibmcloud-destroy",
    "export-artifacts",
]


def test_ci_registers_the_shared_ibmcloud_commands():
    assert praxis.main.commands["ibmcloud-create"] is ibmcloud.create
    assert praxis.main.commands["ibmcloud-destroy"] is ibmcloud.destroy


def test_pipeline_steps_are_registered_commands():
    pipeline = yaml.safe_load((WORKFLOWS / "pipeline-cloud-cluster.yaml").read_text())
    assert pipeline["metadata"]["name"] == ibmcloud.PIPELINE

    job_steps = [
        param["value"]
        for task in [*pipeline["spec"]["tasks"], *pipeline["spec"]["finally"]]
        for param in task["params"]
        if param["name"] == "job-step"
    ]
    assert job_steps == PIPELINE_STEPS

    for step in job_steps:
        assert step in praxis.main.commands, f"pipeline step {step!r} is not a registered command"


def test_ibmcloud_lifecycle_vaults_only_for_the_cloud_pipeline():
    assert praxis._ibmcloud_lifecycle_vaults({"pipeline": "forge-full"}) == []
    assert praxis._ibmcloud_lifecycle_vaults({}) == []

    with pytest.raises(ValueError, match="clusterless: true"):
        praxis._ibmcloud_lifecycle_vaults({"pipeline": ibmcloud.PIPELINE})

    assert praxis._ibmcloud_lifecycle_vaults(
        {"pipeline": ibmcloud.PIPELINE, "clusterless": True}
    ) == [ibmcloud.IBM_CLOUD_VAULT]


def test_resolver_adds_ibm_vault_only_for_provisioned_pipeline(tmp_path, monkeypatch):
    project = Mock()
    project.get_config.side_effect = lambda key, default=None, **_: (
        {"vaults": {"all": []}} if key == "vaults" else default
    )
    monkeypatch.setattr(praxis.config, "project", project)
    monkeypatch.setattr(ibmcloud.ci_lib, "save_exit_status", Mock())

    spec = {"pipeline": "forge-full", "secretRefs": []}
    monkeypatch.setattr(fournos_resolve, "fetch_fournos_job", lambda: ("job", "ns", {"spec": spec}))
    command = praxis.main.commands["resolve-fournos-config"]

    result = CliRunner().invoke(command, ["--dry-run"])
    assert result.exit_code == 0, result.output
    assert spec["secretRefs"] == []

    spec["pipeline"] = ibmcloud.PIPELINE
    spec["clusterless"] = True
    result = CliRunner().invoke(command, ["--dry-run"])
    assert result.exit_code == 0, result.output
    assert spec["secretRefs"] == [ibmcloud.IBM_CLOUD_VAULT]


def test_lifecycle_phase_skips_project_vault_init(tmp_path, monkeypatch):
    project = Mock()
    project.get_config.side_effect = lambda key, default=None, **_: default
    monkeypatch.setattr(praxis.config, "project", project)
    monkeypatch.setattr(ibmcloud.ci_lib, "save_exit_status", Mock())
    monkeypatch.setattr(praxis, "init", Mock())
    monkeypatch.setattr(
        ibmcloud,
        "create_cluster",
        Mock(return_value=(0, ibmcloud.ci_lib.ExitCategory.SUCCESS, "created")),
    )
    vault_init = Mock()
    mlflow_marker = Mock()
    monkeypatch.setattr(praxis, "init_vaults_for_phase", vault_init)
    monkeypatch.setattr(praxis, "ensure_mlflow_destination_marker", mlflow_marker)

    result = CliRunner().invoke(praxis.main, ["ibmcloud-create"])

    assert result.exit_code == 0, result.output
    vault_init.assert_not_called()
    mlflow_marker.assert_not_called()
    praxis.init.assert_called_once()
    ibmcloud.create_cluster.assert_called_once_with()
