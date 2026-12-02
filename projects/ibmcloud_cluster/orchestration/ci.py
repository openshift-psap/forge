#!/usr/bin/env python3
"""Ephemeral IBM Cloud cluster lifecycle, without a workload test phase."""

import json
import logging
import os
from pathlib import Path

import click
import yaml

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.cluster.toolbox.capture_cluster_state.main import run as capture_cluster_state
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci as ci_lib
from projects.core.library import config, env, run, vault
from projects.core.library.export import (
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.ibmcloud_cluster.toolbox.create.main import run as create_ibmcloud
from projects.ibmcloud_cluster.toolbox.destroy.main import run as destroy_ibmcloud
from projects.ibmcloud_cluster.toolbox.public import ClusterConfig, validate_vault_directory

logger = logging.getLogger(__name__)

IBM_CLOUD_VAULT = "ibmcloud-ipi"


def validate_spec(spec: dict) -> None:
    if (
        spec.get("pipeline") != "forge-ibmcloud-create-destroy"
        or spec.get("clusterless") is not True
    ):
        raise ValueError("Use pipeline forge-ibmcloud-create-destroy with clusterless: true")


def write_resource_group_artifact(state_dir: Path) -> None:
    """Save only the IBM resource-group name; keep metadata contents off stdout."""
    metadata_path = state_dir / "install" / "installer" / "metadata.json"
    if not metadata_path.is_file():
        return
    try:
        metadata = json.loads(metadata_path.read_text())
        resource_group = metadata["ibmcloud"]["resourceGroupName"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise ValueError("Installer metadata has no valid IBM resource-group name") from None
    if not isinstance(resource_group, str) or not resource_group:
        raise ValueError("Installer metadata has no valid IBM resource-group name")
    artifact_path = env.ARTIFACT_DIR / "ibmcloud-resource-group.json"
    artifact_path.write_text(json.dumps({"resourceGroupName": resource_group}, indent=2) + "\n")


def shared_state_directory() -> Path:
    if env.FORGE_SHARED_DIR is None:
        raise ValueError("The shared pipeline workspace is required")
    return env.FORGE_SHARED_DIR / "ibmcloud"


def handle_artifact_recovery(state_dir: Path, *, best_effort: bool = False) -> None:
    """Write recovery metadata, optionally preserving an active install failure."""
    try:
        write_resource_group_artifact(state_dir)
    except Exception:
        if not best_effort:
            raise
        logger.warning(
            "Unable to save resource-group recovery artifact; preserving the original installation error"
        )


def write_status_artifact(result: dict) -> None:
    (env.ARTIFACT_DIR / "ibmcloud-status.json").write_text(json.dumps(result, indent=2) + "\n")


def create_cluster() -> int:
    state = shared_state_directory()
    vault.init(mandatory_vaults=[IBM_CLOUD_VAULT])
    vault_dir = str(vault.get_vault_content_path(IBM_CLOUD_VAULT, "ibmcloud-api-key").parent)
    settings = ClusterConfig.model_validate(config.project.get_config("ibmcloud"))
    validate_vault_directory(vault_dir, for_create=True)
    settings_file = state.parent / "ibmcloud-settings.yaml"
    settings_file.write_text(yaml.safe_dump(settings.model_dump()))
    try:
        result = create_ibmcloud(
            state_dir=str(state),
            vault_dir=vault_dir,
            settings_file_path=str(settings_file),
            job_name=os.environ["FJOB_NAME"],
            job_owner=config.project.get_config("ci_job.owner", "", warn=False, print=False) or "",
        )
        capture_cluster_state(
            kubeconfig_path=str(state / "install" / "installer" / "auth" / "kubeconfig"),
            expected_node_count=settings.control_plane.count + settings.workers.count,
        )
    except Exception:
        handle_artifact_recovery(state, best_effort=True)
        raise
    handle_artifact_recovery(state)
    write_status_artifact(result)
    return 0


def destroy_cloud_cluster(state: Path) -> dict:
    try:
        vault_dir = ""
        # Local cleanup after confirmed cloud deletion needs no credentials.
        if (state / "install.started").exists() and not (state / "destroy.succeeded").exists():
            # The vault definition is complete; teardown validates only what it consumes.
            vault.init(optional_vaults=[IBM_CLOUD_VAULT])
            api_key_path = vault.get_vault_content_path(IBM_CLOUD_VAULT, "ibmcloud-api-key")
            if api_key_path is None:
                raise ValueError("The ibmcloud-ipi vault directory is required")
            vault_dir = str(api_key_path.parent)
            validate_vault_directory(vault_dir, for_create=False)
        return destroy_ibmcloud(state_dir=str(state), vault_dir=vault_dir)
    except Exception:
        try:
            ci_lib.add_notification_file(
                "ibmcloud-cleanup-failed",
                "IBM Cloud cleanup failed. Retain the job, PipelineRun, and private PVC "
                "state until cleanup is completed. The resource group is recorded in "
                "ibmcloud-resource-group.json when installer metadata is available.",
            )
        except OSError:
            logger.warning(
                "Unable to write cleanup notification; preserving the original teardown error"
            )
        raise


def destroy_cluster() -> int:
    state = shared_state_directory()
    try:
        handle_artifact_recovery(state)
    finally:
        # Attempt cloud cleanup even if the recovery artifact cannot be written.
        result = destroy_cloud_cluster(state)
    write_status_artifact(result)
    return 0


@click.group(cls=ci_lib.HelpfulGroup)
@click.pass_context
@ci_lib.safe_ci_function
def main(ctx):
    env.init()
    run.init()
    # Teardown uses the saved configuration, even if current overrides are invalid.
    if ctx.invoked_subcommand != "ibmcloud-destroy":
        config.init(Path(__file__).parent, apply_cluster_config=False)
    if ctx.invoked_subcommand == "export-artifacts":
        vault.phase_vault_init(ctx.invoked_subcommand)
        ensure_mlflow_destination_marker()


@main.command("ibmcloud-create")
@click.pass_context
@ci_lib.safe_ci_entrypoint
def create(ctx):
    return create_cluster()


@main.command("ibmcloud-destroy")
@click.pass_context
@ci_lib.safe_ci_entrypoint
def destroy(ctx):
    return destroy_cluster()


main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_funcs=[
            vault.phase_vault_list_all,
            caliper_export_list_vaults,
            caliper_export_list_optional_vaults,
        ],
        spec_resolver_func=validate_spec,
    )
)
main.add_command(caliper_export_entrypoint)


if __name__ == "__main__":
    main()
