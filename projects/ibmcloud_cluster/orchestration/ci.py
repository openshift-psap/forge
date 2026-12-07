#!/usr/bin/env python3
"""Ephemeral IBM Cloud cluster lifecycle, without a workload test phase."""

import json
import logging
import os
import shutil
from pathlib import Path

import click
import yaml

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.cluster.toolbox.capture_cluster_state.main import run as capture_cluster_state
from projects.cluster.toolbox.wait_cluster_ready.main import run as wait_cluster_ready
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
PIPELINE = "forge-cloud-cluster"
LIFECYCLE_PHASES = frozenset({"ibmcloud-create", "ibmcloud-destroy"})


def validate_spec(spec: dict) -> None:
    if spec.get("pipeline") != PIPELINE or spec.get("clusterless") is not True:
        raise ValueError(f"Use pipeline {PIPELINE} with clusterless: true")


def resolve_spec(spec: dict) -> None:
    if spec.get("pipeline") != PIPELINE:
        return
    validate_spec(spec)
    if IBM_CLOUD_VAULT not in spec["secretRefs"]:
        spec["secretRefs"].append(IBM_CLOUD_VAULT)


def init_workload_config(config_dir: Path, phase: str | None) -> None:
    """Initialize project config for a phase of the IBM Cloud pipeline."""
    if phase == "ibmcloud-destroy":
        # Teardown uses installer state and can run with invalid job overrides.
        return
    config.init(config_dir, apply_cluster_config=phase != "ibmcloud-create")


def shared_state_directory() -> Path:
    if env.FORGE_SHARED_DIR is None:
        raise ValueError("The shared pipeline workspace is required")
    return env.FORGE_SHARED_DIR / "ibmcloud"


def write_status_artifact(result: dict) -> None:
    (env.ARTIFACT_DIR / "ibmcloud-status.json").write_text(json.dumps(result, indent=2) + "\n")


def create_cluster() -> int:
    state = shared_state_directory()
    public_dir = Path(os.environ.get("ARTIFACT_BASE_DIR") or env.ARTIFACT_DIR).resolve()
    if state.resolve().is_relative_to(public_dir):
        raise ValueError("IBM Cloud installer state must be outside the public artifact directory")
    vault.init(mandatory_vaults=[IBM_CLOUD_VAULT])
    vault_dir = str(vault.get_vault_content_path(IBM_CLOUD_VAULT, "ibmcloud-api-key").parent)
    settings = ClusterConfig.model_validate(config.project.get_config("ibmcloud"))
    validate_vault_directory(vault_dir, for_create=True)
    settings_file = state.parent / "ibmcloud-settings.yaml"
    settings_file.write_text(yaml.safe_dump(settings.model_dump()))
    result = create_ibmcloud(
        state_dir=str(state),
        vault_dir=vault_dir,
        settings_file_path=str(settings_file),
        job_name=os.environ["FJOB_NAME"],
        job_owner=config.project.get_config("ci_job.owner", "", warn=False, print=False) or "",
    )
    kubeconfig = state / "install" / "installer" / "auth" / "kubeconfig"
    if not kubeconfig.is_file():
        raise FileNotFoundError(f"Installer kubeconfig is missing: {kubeconfig}")
    previous_kubeconfig = os.environ.get("KUBECONFIG")
    os.environ["KUBECONFIG"] = str(kubeconfig)
    try:
        wait_cluster_ready(
            expected_control_plane_count=settings.control_plane.count,
            expected_worker_count=settings.workers.count,
        )
        capture_cluster_state()
    finally:
        if previous_kubeconfig is None:
            os.environ.pop("KUBECONFIG", None)
        else:
            os.environ["KUBECONFIG"] = previous_kubeconfig

    # Workload tasks mount only this directory.
    target = state / "target"
    target.mkdir(mode=0o700)
    with kubeconfig.open("rb") as source, (target / "kubeconfig").open("xb") as destination:
        os.fchmod(destination.fileno(), 0o600)
        shutil.copyfileobj(source, destination)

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
                "state until cleanup is completed. The create toolbox saves the "
                "resource-group name when installer metadata is available.",
            )
        except OSError:
            logger.warning(
                "Unable to write cleanup notification; preserving the original teardown error"
            )
        raise


def destroy_cluster() -> int:
    state = shared_state_directory()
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
