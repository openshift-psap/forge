#!/usr/bin/env python3
"""
AG Praxis Forge Project CI Operations
"""

import logging
import pathlib
import signal
import types
from datetime import datetime

import click

from projects.ag_praxis.orchestration import prepare_phase, test_phase
from projects.ag_praxis.orchestration.slack_provider import PraxisSlackProvider
from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.core.agentic_review.config_review import trigger_config_review_for_ci
from projects.core.agentic_review.failure_review import agent_review_on_failure
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci as ci_lib
from projects.core.library import config, env, run, vault

# from projects.core.library.ci import ensure_kubeconfig_works
from projects.core.library.export import (
    caliper_agentic_list_vaults,
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.core.nightly.entrypoint import nightly_entrypoint
from projects.core.orchestration.replot import caliper_replot_entrypoint
from projects.ibmcloud_cluster.orchestration import ci as ibmcloud
from projects.rhoai.library.deploy import list_mandatory_vaults as rhoai_list_mandatory_vaults

logger = logging.getLogger(__name__)


def init(presets=None):
    env.init()
    run.init()
    run.register_signal_callback(_signal_callback)

    if presets:
        config.write_variables_override(presets=presets)

    config.init(pathlib.Path(__file__).parent)


def _catalog_vault() -> str:
    return config.project.get_config("platform.rhoai.custom_catalog.pull_secret.vault.name")


def init_vaults_for_phase(phase: str):
    """Initialize vaults for a specific CI phase."""

    extra_mandatory = []
    if phase == "prepare":
        extra_mandatory.extend(rhoai_list_mandatory_vaults())

    if phase == "nightly":
        # The nightly handler resolves the catalog digest (quay pull secret)
        # and queries/exports MLflow (verifier + status metadata).
        extra_mandatory.extend([_catalog_vault(), *caliper_export_list_vaults()])

    vault.phase_vault_init(phase, extra_mandatory=(extra_mandatory or None))


def _resolve_nightly_vault(spec: dict) -> None:
    if spec.get("pipeline") == "nightly":
        spec["secretRefs"] = list(dict.fromkeys([*spec["secretRefs"], _catalog_vault()]))


def _ibmcloud_lifecycle_vaults(spec: dict) -> list[str]:
    """Request the IBM Cloud vault only for the ephemeral cluster pipeline.

    The forge-cloud-cluster pipeline provisions the cluster before the workload
    phases run; the lifecycle commands validate the spec and manage their own
    vaults.
    """
    if spec.get("pipeline") != ibmcloud.PIPELINE:
        return []

    ibmcloud.validate_spec(spec)
    return [ibmcloud.IBM_CLOUD_VAULT]


def _signal_callback(sig, frame, log_file):
    env.reset_artifact_dir()

    sig_name = signal.Signals(sig).name
    logger.info(f"Signal callback: received {sig_name}")
    if not log_file:
        return

    module_name = (
        pathlib.Path(__file__)
        .relative_to(env.FORGE_HOME)
        .with_suffix("")
        .as_posix()
        .replace("/", ".")
    )
    with log_file.open("a") as f:
        f.write(
            f"{datetime.now()}: {module_name}.{_signal_callback.__qualname__} {sig_name} handler\n"
        )


@click.group(cls=ci_lib.HelpfulGroup)
@click.option("--preset", multiple=True, help="Set preset configuration before starting")
@click.pass_context
@ci_lib.safe_ci_function
@agent_review_on_failure
def main(ctx, preset):
    """AG Praxis testing project CI operations for FORGE."""
    ctx.ensure_object(types.SimpleNamespace)

    presets_list = [p for item in preset for p in item.split(",")]

    if presets_list:
        logger.info(f"Setting preset configuration from CLI: {presets_list}")

    init(presets_list)

    if ctx.invoked_subcommand == "resolve-fournos-config":
        logger.info("No need to initialize the vaults for the resolve step")
        return

    if ctx.invoked_subcommand in ibmcloud.LIFECYCLE_PHASES:
        logger.info("The IBM Cloud lifecycle commands manage their own vaults")
        return

    init_vaults_for_phase(ctx.invoked_subcommand)
    ensure_mlflow_destination_marker()

    # Read by the export-artifacts entrypoint (send_completion_notifications);
    # inert for the other phases -- PraxisSlackProvider.should_notify decides
    # at notification time whether a run warrants a Slack message.
    ctx.obj.notification_provider = PraxisSlackProvider()

    # if ctx.invoked_subcommand != "export-artifacts":
    #    ensure_kubeconfig_works()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def pre_cleanup(ctx):
    """Cleanup phase - Clean up resources and finalize."""
    return prepare_phase.cleanup()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def prepare(ctx):
    """Prepare phase - Set up the cluster ecosystem."""
    return prepare_phase.prepare()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def preflight(ctx) -> int:
    """Preflight check phase - Validate that the cluster if ready for testing."""

    prepare_phase.preflight()

    return 0


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def test(ctx):
    """Test phase - Execute the main testing logic."""

    # Trigger config review analysis
    trigger_config_review_for_ci(env.BASE_ARTIFACT_DIR)

    return test_phase.test()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def post_cleanup(ctx):
    """Cleanup phase - Clean up the cluster resources and ecosystem."""
    return prepare_phase.cleanup()


main.add_command(caliper_export_entrypoint)
main.add_command(caliper_replot_entrypoint)
main.add_command(nightly_entrypoint)
main.add_command(ibmcloud.create)
main.add_command(ibmcloud.destroy)

main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_funcs=[
            vault.phase_vault_list_all,
            rhoai_list_mandatory_vaults,
            caliper_export_list_vaults,
            caliper_export_list_optional_vaults,
            caliper_agentic_list_vaults,
        ],
        hardware_resolver_func=test_phase.fournos_resolve_hardware_request,
        spec_resolver_func=_resolve_nightly_vault,
        spec_vault_list_func=_ibmcloud_lifecycle_vaults,
    )
)


if __name__ == "__main__":
    main()
