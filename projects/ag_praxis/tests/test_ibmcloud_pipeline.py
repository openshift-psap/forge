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
from projects.ibmcloud_cluster.toolbox.public import ClusterConfig

WORKFLOWS = Path(__file__).resolve().parents[3] / "fournos/gitops/base/workflows"
ORCHESTRATION_D = Path(praxis.__file__).parent
CONFIG_D = ORCHESTRATION_D / "config.d"
CORE_NIGHTLY_BASE_CONFIG = (
    Path(praxis.__file__).parents[3] / "projects/core/nightly/base_config.yaml"
)
PIPELINE_STEPS = [
    "ibmcloud-create",
    "prepare",
    "preflight",
    "test",
    "ibmcloud-destroy",
    "export-artifacts",
]


def _nightly_chunk() -> dict:
    chunk = yaml.safe_load((CONFIG_D / "nightly.yaml").read_text())
    return {key: value for key, value in chunk.items() if not key.startswith("__")}


def _project_presets() -> dict:
    presets = {}
    for preset_file in sorted((ORCHESTRATION_D / "presets.d").glob("*.yaml")):
        for key, value in yaml.safe_load(preset_file.read_text()).items():
            if not key.startswith("__"):
                presets[key] = value
    return presets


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


def test_nightly_default_child_targets_the_persistent_cluster():
    """Without a variant preset, the child targets the cluster pinned in the chunk.

    The pipeline is absent from the chunk: it inherits the default from the
    core nightly base config, and no ephemeral-cluster preset rides in the
    child args.
    """
    chunk = _nightly_chunk()
    fjob = chunk["fjob"]

    assert fjob["cluster"]  # a pinned cluster: the child is not clusterless
    assert "pipeline" not in fjob
    assert "kpouget-llmd-shape" not in chunk["forge"]["args"]


def test_nightly_target_presets():
    """The two target presets select the child job's cluster and pipeline.

    The relations are checked against their single sources: the default
    target comes from the nightly chunk (config.d/nightly.yaml) and the
    base pipeline from the core nightly base config, so the presets cannot
    drift from them.
    """
    presets = _project_presets()
    chunk = _nightly_chunk()
    base_config = yaml.safe_load(CORE_NIGHTLY_BASE_CONFIG.read_text())

    # `nightly-llmd` restates the default target: the chunk's cluster and
    # the base config's pipeline.
    llmd = presets["nightly-llmd"]
    assert llmd["nightly.fjob.cluster"] == chunk["fjob"]["cluster"]
    assert llmd["nightly.fjob.pipeline"] == base_config["fjob"]["pipeline"]

    # `nightly-ibmcloud` switches to a clusterless cloud-cluster child job;
    # cluster: null makes the nightly handler submit it clusterless, which
    # the pipeline's validate_spec requires, and the resolver then requests
    # the ibmcloud-ipi vault (see
    # test_resolver_adds_ibm_vault_only_for_provisioned_pipeline).
    ibm = presets["nightly-ibmcloud"]
    assert ibm["nightly.fjob.cluster"] is None
    assert ibm["nightly.fjob.pipeline"] == ibmcloud.PIPELINE
    # the child args are the default args plus the ephemeral-cluster profile
    assert ibm["nightly.forge.args"] == [*chunk["forge"]["args"], "kpouget-llmd-shape"]


def test_nightly_ibmcloud_preset_switches_the_child_target(tmp_path, monkeypatch):
    """End-to-end through the config machinery, as the parent nightly run applies it.

    write_variables_override + config.init is what a parent job does with its
    presets; the nightly handler then reads nightly.fjob.* (its @requires)
    and submits the child accordingly.
    """
    from projects.core.library import config, env

    monkeypatch.setattr(config, "project", config.project)  # restored after the test

    with env.TempArtifactDir(tmp_path):
        config.write_variables_override(presets=["nightly-ibmcloud"])
        config.init(ORCHESTRATION_D)

        ibm = _project_presets()["nightly-ibmcloud"]
        assert config.project.get_config("nightly.fjob.cluster") is None
        assert config.project.get_config("nightly.fjob.pipeline") == ibmcloud.PIPELINE
        assert config.project.get_config("nightly.forge.args") == ibm["nightly.forge.args"]


def test_nightly_ibmcloud_child_settings_validate(tmp_path, monkeypatch):
    """The provisioning settings of the nightly-ibmcloud child must validate.

    Simulates the child run: its project.args are the forge.args the
    `nightly-ibmcloud` preset passes, so the `kpouget-llmd-shape` preset
    applies on top of the component defaults
    (projects/ibmcloud_cluster/defaults.yaml) merged into the project's
    config.d/ibmcloud.yaml chunk.

    The shape values live only in the preset — this test does not restate
    them. It checks the wiring delivers a complete, self-consistent
    ClusterConfig: every provisioning value the create toolbox requires is
    filled (the machine shape by the preset, base_domain and the release
    payload by the component defaults), and ClusterConfig enforces the
    region/zones consistency, the machine types, and the payload selection
    (digest pin or `{version}-{arch}` tag).
    """
    from projects.core.library import config, env

    monkeypatch.setattr(config, "project", config.project)  # restored after the test
    child_args = _project_presets()["nightly-ibmcloud"]["nightly.forge.args"]

    with env.TempArtifactDir(tmp_path):
        config.write_variables_override(presets=child_args)
        config.init(ORCHESTRATION_D)

        # raises unless every required value is present and consistent
        cluster = ClusterConfig.model_validate(config.project.get_config("ibmcloud"))

    assert cluster.base_domain  # from the component defaults
    assert cluster.ocp.pullspec()  # ditto
