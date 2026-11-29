"""Private-image vault selection through existing Forge configuration boundaries."""

from pathlib import Path

import pytest
import yaml

from projects.core.ci_entrypoint import fournos_resolve
from projects.core.library import config, export, vault
from projects.inference_playbooks.orchestration import test_phase

ROOT = Path(__file__).resolve().parents[3]
PRIVATE_VAULT = "psap-forge-private-images"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(config.env, "ARTIFACT_DIR", tmp_path / "artifacts")
    config_dir = ROOT / "projects/inference_playbooks/orchestration/config.d"
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                name: yaml.safe_load((config_dir / f"{name}.yaml").read_text())
                for name in ("vaults", "caliper", "agentic")
            }
        )
    )
    project = config.Config(path)
    monkeypatch.setattr(config, "project", project)
    return project


def opt_in(project, tmp_path):
    overrides = tmp_path / "overrides.yaml"
    overrides.write_text(yaml.safe_dump({"vaults.test": [PRIVATE_VAULT]}))
    project.apply_config_overrides(variable_overrides_path=overrides)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("exports", [False, True])
def test_resolved_secret_refs_preserve_hf_and_export_selection(
    project, tmp_path, monkeypatch, enabled, exports
):
    if enabled:
        opt_in(project, tmp_path)
    for key in (
        "caliper.export.backend.mlflow.enabled",
        "caliper.postprocess.s3.import.enabled",
        "caliper.postprocess.s3.export.enabled",
    ):
        project.set_config(key, exports)
    job = {"spec": {}}
    captured = []
    monkeypatch.setattr(fournos_resolve, "is_interactive_tty", lambda: False)
    monkeypatch.setattr(fournos_resolve, "fetch_fournos_job", lambda: ("job", "namespace", job))
    monkeypatch.setattr(
        fournos_resolve, "update_fournos_job", lambda name, namespace, obj: captured.append(obj)
    )
    monkeypatch.setattr(fournos_resolve, "_patch_resolver_status", lambda *args: None)

    assert (
        fournos_resolve._execute_fournos_resolve(
            vault_functions=[
                vault.phase_vault_list_all,
                export.caliper_export_list_vaults,
                export.caliper_export_list_optional_vaults,
                export.caliper_agentic_list_vaults,
            ]
        )
        == 0
    )

    expected = {"psap-forge-hf"}
    if enabled:
        expected.add(PRIVATE_VAULT)
    if exports:
        expected.update(
            {"psap-forge-aws-s3-export", "psap-forge-mlflow-export", "psap-forge-notifications"}
        )
    assert len(captured) == 1
    assert set(captured[0]["spec"]["secretRefs"]) == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_missing_private_vault_is_required_only_after_opt_in(
    project, tmp_path, monkeypatch, caplog, enabled
):
    if enabled:
        opt_in(project, tmp_path)
    monkeypatch.setattr(vault, "_vault_manager", None)
    monkeypatch.setattr(vault, "_strict_validation_enabled", True)
    monkeypatch.setattr(vault.env, "FORGE_HOME", ROOT, raising=False)
    monkeypatch.setattr(vault.env, "running_inside_fournos", lambda: True)
    monkeypatch.delenv("PSAP_FORGE_PRIVATE_IMAGES_SECRET_PATH", raising=False)
    monkeypatch.delenv("PSAP_FORGE_HF_SECRET_PATH", raising=False)
    if enabled:
        with pytest.raises(RuntimeError, match="mandatory vaults failed validation"):
            vault.phase_vault_init("test", include_framework_vaults=False)
        assert f"Vault '{PRIVATE_VAULT}' failed validation" in caplog.text
    else:
        vault.phase_vault_init("test", include_framework_vaults=False)
        assert PRIVATE_VAULT not in vault.get_vault_manager().list_vaults()


def test_private_recipe_without_opt_in_fails_before_loading_vault(project, monkeypatch):
    monkeypatch.setattr(
        test_phase,
        "_manifest_bundle_from_recipe",
        lambda recipe: {"private_image": {"image_visibility": "private", "image_env": "RC_IMAGE"}},
    )
    monkeypatch.setattr(
        test_phase.PrivateImage,
        "load",
        lambda *args, **kwargs: pytest.fail("Vault must not be read without explicit opt-in"),
    )
    with pytest.raises(ValueError, match=r"/var vaults.test: \[psap-forge-private-images\]"):
        test_phase._launch_recipe("private-recipe", {})


def test_opted_in_private_recipe_reaches_vault_loading(project, tmp_path, monkeypatch):
    opt_in(project, tmp_path)
    binding = {"image_visibility": "private", "image_env": "RC_IMAGE"}
    monkeypatch.setattr(
        test_phase, "_manifest_bundle_from_recipe", lambda recipe: {"private_image": binding}
    )

    def unavailable(actual_binding, **kwargs):
        assert actual_binding == binding
        raise ValueError("private image binding is unavailable in the mounted vault")

    monkeypatch.setattr(test_phase.PrivateImage, "load", unavailable)
    with pytest.raises(ValueError, match="binding is unavailable"):
        test_phase._launch_recipe("private-recipe", {})
