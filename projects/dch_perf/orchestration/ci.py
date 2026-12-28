#!/usr/bin/env python3
"""CI entrypoint for the staged DCH prepare/cleanup proof."""

from __future__ import annotations

import pathlib

import click

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci as ci_lib
from projects.core.library import config, env, run, vault
from projects.core.library.ci import ensure_kubeconfig_works
from projects.core.library.export import (
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.dch_perf.orchestration import prepare_dch_perf
from projects.ibmcloud_cluster.orchestration import ci as ibmcloud

ORCH = pathlib.Path(__file__).parent
PIPELINE = "forge-dch-prepare-cleanup"


def _ibmcloud_lifecycle_vaults(spec: dict) -> list[str]:
    if spec.get("pipeline") != PIPELINE:
        return []
    ibmcloud.validate_spec(spec, pipeline=PIPELINE)
    return [ibmcloud.IBM_CLOUD_VAULT]


@click.group(cls=ci_lib.HelpfulGroup)
@click.pass_context
@ci_lib.safe_ci_function
def main(ctx: click.Context) -> None:
    env.init()
    run.init()
    config.init(ORCH)
    if ctx.invoked_subcommand == "resolve-fournos-config":
        return
    if ctx.invoked_subcommand in ibmcloud.LIFECYCLE_PHASES:
        return
    vault.phase_vault_init(ctx.invoked_subcommand)
    if ctx.invoked_subcommand == "export-artifacts":
        ensure_mlflow_destination_marker()
    else:
        ensure_kubeconfig_works()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def prepare(_ctx: click.Context) -> int:
    return prepare_dch_perf.prepare()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def pre_cleanup(_ctx: click.Context) -> int:
    return prepare_dch_perf.cleanup()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def post_cleanup(_ctx: click.Context) -> int:
    return prepare_dch_perf.cleanup()


main.add_command(ibmcloud.create)
main.add_command(ibmcloud.destroy)
main.add_command(caliper_export_entrypoint)
main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_funcs=[
            vault.phase_vault_list_all,
            caliper_export_list_vaults,
            caliper_export_list_optional_vaults,
        ],
        spec_vault_list_func=_ibmcloud_lifecycle_vaults,
    )
)


if __name__ == "__main__":
    main()
