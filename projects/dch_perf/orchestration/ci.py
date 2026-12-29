#!/usr/bin/env python3
"""Run the DCH lifecycle on the cluster selected by Fournos."""

from pathlib import Path
from types import SimpleNamespace

import click

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci, config, env, run, vault
from projects.core.library.export import (
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.core.notifications.caliper_slack import CaliperSlackProvider
from projects.dch_perf.orchestration import cleanup_phase, prepare_phase
from projects.dch_perf.orchestration.target import selected_cluster


@click.group(cls=ci.HelpfulGroup)
@click.pass_context
@ci.safe_ci_function
def main(ctx):
    env.init()
    run.init()
    config.init(Path(__file__).parent, apply_cluster_config=False)
    phase = ctx.invoked_subcommand
    if phase == "resolve-fournos-config":
        return
    vault.phase_vault_init(phase, include_framework_vaults=phase == "export-artifacts")
    if phase == "export-artifacts":
        if config.project.get_config("notifications.slack.channel_id"):
            ctx.ensure_object(SimpleNamespace).notification_provider = CaliperSlackProvider()
        ensure_mlflow_destination_marker()
        return
    ctx.with_resource(selected_cluster(config.project.get_config("target")))
    ci.ensure_kubeconfig_works()


@main.command()
@ci.safe_ci_entrypoint
def prepare():
    """Install DCH and provision the test environment."""
    return prepare_phase.prepare()


@main.command()
@ci.safe_ci_entrypoint
def preflight():
    return prepare_phase.preflight()


@main.command()
@ci.safe_ci_entrypoint
def test():
    raise ValueError("The prepare-cleanup preset requires skip.test=true")


@main.command()
@ci.safe_ci_entrypoint
def pre_cleanup():
    return cleanup_phase.pre_cleanup()


@main.command()
@ci.safe_ci_entrypoint
def post_cleanup():
    return cleanup_phase.post_cleanup()


main.add_command(caliper_export_entrypoint)
main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_funcs=[
            vault.phase_vault_list_all,
            caliper_export_list_vaults,
            caliper_export_list_optional_vaults,
        ],
    )
)

if __name__ == "__main__":
    main()
