import pytest
import yaml

from projects.core.ci_entrypoint.fournos import (
    MissingClusterAssignmentError,
    load_fjob_yaml,
    parse_and_save_pr_arguments_fournos,
    transform_fournos_config_to_variable_overrides,
)
from projects.core.ci_entrypoint.prepare_ci import CI_METADATA_DIRNAME
from projects.core.library import env


def _fjob(spec: dict, status: dict | None = None) -> dict:
    return {
        "metadata": {"name": "pool-job"},
        "spec": {"executionEngine": {"forge": {"project": "rhaiis"}}, **spec},
        "status": status or {},
    }


def test_pool_job_uses_assigned_cluster_for_forge_config() -> None:
    fjob = _fjob(
        {
            "clusterPool": "rhaiis-cpt-pool",
            "executionEngine": {
                "forge": {
                    "project": "rhaiis",
                    "configOverrides": {"ci_job.cluster": "zeus"},
                }
            },
        },
        {"phase": "Running", "cluster": "hera"},
    )

    overrides = transform_fournos_config_to_variable_overrides(fjob)

    assert overrides["ci_job.cluster"] == "hera"


def test_fournos_yaml_loader_preserves_assigned_cluster(tmp_path) -> None:
    fjob_path = tmp_path / "fournos_fjob.yaml"
    fjob_path.write_text(
        yaml.safe_dump(
            _fjob(
                {"clusterPool": "rhaiis-cpt-pool"},
                {"phase": "Admitted", "cluster": "hera"},
            )
        )
    )

    fjob, spec = load_fjob_yaml(fjob_path)

    assert spec["clusterPool"] == "rhaiis-cpt-pool"
    assert transform_fournos_config_to_variable_overrides(fjob)["ci_job.cluster"] == "hera"


def test_resolving_pool_job_has_no_cluster_override() -> None:
    fjob = _fjob(
        {
            "clusterPool": "rhaiis-cpt-pool",
            "executionEngine": {
                "forge": {
                    "project": "rhaiis",
                    "configOverrides": {"ci_job.cluster": "zeus"},
                }
            },
        },
        {"phase": "Resolving"},
    )

    overrides = transform_fournos_config_to_variable_overrides(fjob)

    assert "ci_job.cluster" not in overrides


def test_primary_with_pool_uses_primary_for_resolution_and_assignment_for_execution() -> None:
    spec = {"cluster": "hera", "clusterPool": "rhaiis-cpt-pool"}
    resolving = _fjob(spec, {"phase": "Resolving"})
    admitted = _fjob(spec, {"phase": "Admitted", "cluster": "zeus"})

    assert transform_fournos_config_to_variable_overrides(resolving)["ci_job.cluster"] == "hera"
    assert transform_fournos_config_to_variable_overrides(admitted)["ci_job.cluster"] == "zeus"


def test_admitted_pool_job_requires_an_assigned_cluster() -> None:
    fjob = _fjob({"clusterPool": "rhaiis-cpt-pool"}, {"phase": "Admitted"})

    with pytest.raises(ValueError, match="no assigned cluster"):
        transform_fournos_config_to_variable_overrides(fjob)


@pytest.mark.parametrize("block_notifications_dir", [False, True])
def test_preparation_reports_missing_cluster_assignment(
    tmp_path, monkeypatch, caplog, block_notifications_dir
) -> None:
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", tmp_path)
    monkeypatch.delenv("FJOB_NAME", raising=False)
    monkeypatch.delenv("FOURNOS_SECRETS", raising=False)
    fjob = _fjob({"clusterPool": "rhaiis-cpt-pool"}, {"phase": "Admitted"})
    (tmp_path / "fournos_fjob.yaml").write_text(yaml.safe_dump(fjob))

    metadata_dir = tmp_path / CI_METADATA_DIRNAME
    notifications_dir = metadata_dir / "notifications"
    if block_notifications_dir:
        metadata_dir.mkdir()
        notifications_dir.touch()

    with pytest.raises(MissingClusterAssignmentError, match="no assigned cluster") as error:
        parse_and_save_pr_arguments_fournos()

    if block_notifications_dir:
        assert any(
            record.name == "projects.core.library.ci"
            and "Failed to create notification file for FOURNOS_CLUSTER_ASSIGNMENT_MISSING"
            in record.getMessage()
            for record in caplog.records
        )
    else:
        notification = notifications_dir / "000__FOURNOS_CLUSTER_ASSIGNMENT_MISSING.txt"
        assert notification.read_text() == str(error.value)
    assert "pool-job" in str(error.value)
    assert "status.cluster" in str(error.value)
    assert not (metadata_dir / "variable_overrides.yaml").exists()


@pytest.mark.parametrize("status", [None, {}, {"phase": "Resolving"}])
def test_pre_admission_pinned_job_uses_spec_cluster(status) -> None:
    fjob = _fjob({"cluster": "zeus"})
    if status is None:
        del fjob["status"]
    else:
        fjob["status"] = status

    overrides = transform_fournos_config_to_variable_overrides(fjob)

    assert overrides["ci_job.cluster"] == "zeus"


def test_admitted_pinned_job_uses_assigned_cluster() -> None:
    fjob = _fjob(
        {"cluster": "zeus"},
        {"phase": "Admitted", "cluster": "hera"},
    )

    overrides = transform_fournos_config_to_variable_overrides(fjob)

    assert overrides["ci_job.cluster"] == "hera"


def test_admitted_pinned_job_requires_an_assigned_cluster() -> None:
    fjob = _fjob({"cluster": "zeus"}, {"phase": "Admitted"})

    with pytest.raises(ValueError, match="no assigned cluster"):
        transform_fournos_config_to_variable_overrides(fjob)


def test_clusterless_job_has_no_target_cluster() -> None:
    fjob = _fjob(
        {
            "clusterless": True,
            "executionEngine": {
                "forge": {
                    "project": "rhaiis",
                    "configOverrides": {"ci_job.cluster": "zeus"},
                }
            },
        },
        {"phase": "Admitted", "cluster": "[clusterless]"},
    )

    overrides = transform_fournos_config_to_variable_overrides(fjob)

    assert "ci_job.cluster" not in overrides
