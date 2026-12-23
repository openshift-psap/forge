#!/usr/bin/env python3
"""MLflow benchmark infrastructure phases."""

import types
from pathlib import Path

import click

from projects.agentic_tools.ci_base import CIApp
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci, config, env, run, vault
from projects.core.library.export import (
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.core.orchestration.replot import caliper_replot_entrypoint
from projects.mlflow.orchestration import cleanup_phase, prepare_phase, test_phase

IBM_CLOUD_PIPELINE = "forge-cloud-cluster"
IBM_CLOUD_VAULT = "ibmcloud-ipi"
IBM_CLOUD_LIFECYCLE_PHASES = frozenset({"ibmcloud-create", "ibmcloud-destroy"})


def _validate_pipeline_spec(spec: dict) -> None:
    """Validate the IBM lifecycle only when the cloud pipeline is selected."""
    if spec.get("pipeline") == IBM_CLOUD_PIPELINE:
        if spec.get("clusterless") is not True:
            raise ValueError(f"Use pipeline {IBM_CLOUD_PIPELINE} with clusterless: true")
        execution_engine = spec.get("executionEngine") or {}
        forge_config = execution_engine.get("forge") or {}
        args = forge_config.get("args")
        project_config = config.project
        has_deployment_preset = False
        if isinstance(args, list) and project_config is not None:
            for preset_name in args:
                try:
                    preset = project_config.resolve_preset(preset_name)
                except (TypeError, ValueError):
                    continue
                if preset.get("platform.mode") in ("standalone", "upstream"):
                    has_deployment_preset = True
                    break
        if not has_deployment_preset:
            raise ValueError(
                "The MLflow IBM Cloud pipeline requires a preset that selects an MLflow backend"
            )


def _list_fournos_vaults(spec: dict) -> list[str]:
    """Include the IBM Cloud key only for jobs that provision an IBM cluster."""
    vaults = [
        *vault.phase_vault_list_all(),
        *caliper_export_list_vaults(),
        *caliper_export_list_optional_vaults(),
    ]
    if spec.get("pipeline") == IBM_CLOUD_PIPELINE:
        _validate_pipeline_spec(spec)
        vaults.append(IBM_CLOUD_VAULT)
    return list(dict.fromkeys(vaults))


@click.group(cls=ci.HelpfulGroup)
@click.pass_context
@ci.safe_ci_function
def main(ctx):
    """Manage the MLflow benchmark infrastructure."""
    ctx.ensure_object(types.SimpleNamespace)
    env.init()
    run.init()
    config.init(Path(__file__).parent)
    lifecycle_phase = ctx.invoked_subcommand in IBM_CLOUD_LIFECYCLE_PHASES
    if ctx.invoked_subcommand != "resolve-fournos-config" and not lifecycle_phase:
        extra_mandatory = (
            caliper_export_list_vaults() if ctx.invoked_subcommand == "nightly" else None
        )
        vault.phase_vault_init(
            ctx.invoked_subcommand,
            include_framework_vaults=False,
            extra_mandatory=extra_mandatory,
        )
    channel_id = config.project.get_config(
        "notifications.slack.channel_id", None, print=False, warn=False
    )
    if channel_id:
        from projects.core.notifications.caliper_slack import CaliperSlackProvider

        ctx.obj.notification_provider = CaliperSlackProvider()
    if ctx.invoked_subcommand not in (
        "export-artifacts",
        "replot",
        "nightly",
        "resolve-fournos-config",
        *IBM_CLOUD_LIFECYCLE_PHASES,
    ):
        ci.ensure_kubeconfig_works()


@main.command()
@ci.safe_ci_entrypoint
@config.requires(platform="platform", images="images", operator="operator", rhoai="rhoai")
def prepare(_cfg):
    """Prepare RHOAI or standalone operators; upstream runs without one."""
    return prepare_phase.run(_cfg)


@main.command()
@ci.safe_ci_entrypoint
def test():
    """Verify the stack and benchmark agent replay across the configured matrix."""
    return test_phase.run_matrix()


@main.command()
@ci.safe_ci_entrypoint
@config.requires(namespace="platform.namespace")
def pre_cleanup(_cfg):
    """Delete the disposable benchmark stack."""
    return cleanup_phase.run(_cfg.namespace)


@main.command()
@ci.safe_ci_entrypoint
@config.requires(platform="platform")
def post_cleanup(_cfg):
    """Clean up test resources before removing the MLflow operator."""
    return cleanup_phase.run_platform_cleanup(_cfg.platform)


main.add_command(caliper_export_entrypoint)
main.add_command(caliper_replot_entrypoint)
main.add_command(
    create_fournos_resolve_entrypoint(
        spec_vault_list_func=_list_fournos_vaults,
        spec_resolver_func=_validate_pipeline_spec,
    )
)
_shared_ci_commands = (
    CIApp(
        project_name="mlflow",
        description="Shared FORGE commands",
        config_dir=Path(__file__).parent,
        phases={},
    )
    .build()
    .commands
)
for _command_name in sorted(IBM_CLOUD_LIFECYCLE_PHASES):
    main.add_command(_shared_ci_commands[_command_name])


@main.command()
@ci.safe_ci_entrypoint
def nightly() -> None:
    """Check the source selected by the applied nightly status preset."""
    from projects.core.nightly.handler import run as run_nightly

    outcome = run_nightly()
    if outcome not in ("success", "no-op"):
        raise RuntimeError(f"Unexpected nightly outcome: {outcome!r}")


@main.command()
@ci.safe_ci_entrypoint
def preflight():
    """Check the cluster has enough schedulable workers for the MLflow test."""
    from projects.mlflow.orchestration.preflight_phase import run as run_preflight

    return run_preflight()


if __name__ == "__main__":
    main()
