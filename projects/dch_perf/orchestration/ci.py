#!/usr/bin/env python3
"""Run the DCH lifecycle on the cluster selected by Fournos."""

import hashlib
import os
from pathlib import Path

import click

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.cluster.toolbox import deploy_postgres
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.library import ci, config, env, run, vault
from projects.core.library.export import (
    caliper_export_entrypoint,
    caliper_export_list_optional_vaults,
    caliper_export_list_vaults,
)
from projects.dch_perf.orchestration.target import selected_cluster
from projects.dch_perf.toolbox import cleanup, readiness
from projects.dch_perf.toolbox import prepare as install


def namespace():
    job = os.getenv("FJOB_NAME") or os.getenv("DCH_RUN_ID")
    if not job:
        raise ValueError("FJOB_NAME or DCH_RUN_ID is required for cleanup ownership")
    return "dch-" + hashlib.sha256(job.encode()).hexdigest()[:20]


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
        ensure_mlflow_destination_marker()
        return
    ctx.with_resource(selected_cluster(config.project.get_config("target")))


@main.command()
@ci.safe_ci_entrypoint
def prepare():
    ns = namespace()
    install.run(namespace=ns, source_commit=config.project.get_config("dch_perf.source_commit"))
    deploy_postgres.run(
        namespace=ns,
        image=config.project.get_config("dch_perf.postgres_image"),
        pvc="postgres",
        credential_secret_name="postgres",
        ca_configmap="postgres-ca",
        username="dch",
        database="dch",
    )
    readiness.run(namespace=ns, create=True)


@main.command()
@ci.safe_ci_entrypoint
def preflight():
    readiness.run(namespace=namespace(), create=False)


@main.command()
@ci.safe_ci_entrypoint
def test():
    raise ValueError("The prepare-cleanup preset requires skip.test=true")


@main.command()
@ci.safe_ci_entrypoint
def pre_cleanup():
    cleanup.run(namespace=namespace())


@main.command()
@ci.safe_ci_entrypoint
def post_cleanup():
    cleanup.run(namespace=namespace())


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
