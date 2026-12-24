#!/usr/bin/env python3

"""Independent Forge lifecycle for the standalone multi-turn Praxis stack."""

import re
from pathlib import Path

import click
import yaml

from projects.ag_praxis.toolbox.praxis_standalone import (
    multiturn_praxis,
    prepare_praxis,
    verify_praxis,
)
from projects.cluster.toolbox import deploy_postgres
from projects.core.library import ci, config, env, run
from projects.kserve.toolbox.deploy_k8s_vllm_sim import main as deploy_sim_command


@click.group()
@ci.safe_ci_function
def main():
    """Prepare or retain the standalone application between benchmark runs."""
    env.init()
    run.init()
    config.init(Path(__file__).parent, apply_cluster_config=False)


def deployment_options(command):
    command = click.option("--praxis-image", help="Full pullable Praxis image, by tag or digest.")(
        command
    )
    return click.option(
        "--praxis-version", help="Exact image tag in the configured Praxis repository."
    )(command)


def selected_inputs(praxis_image, praxis_version):
    get = config.project.get_config
    stack = dict(get("multiturn.stack"))
    unexpected = stack.keys() - {"praxis", "postgres", "results"}

    if unexpected:
        raise click.UsageError(
            f"Unknown multiturn.stack settings: {', '.join(sorted(unexpected))}. "
            "Use the component settings in config.d/multiturn.yaml and platform.sim for the simulator."
        )
    if praxis_image is not None and praxis_version is not None:
        raise click.UsageError("Choose either --praxis-version or --praxis-image")
    if praxis_version is not None:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", praxis_version):
            raise click.UsageError("--praxis-version takes an exact container image tag")
        configured = stack["praxis"]["image"]
        if not configured:
            raise click.UsageError("Set multiturn.stack.praxis.image or supply --praxis-image")
        path, slash, last = configured.split("@", 1)[0].rpartition("/")
        praxis_image = f"{path}{slash}{last.split(':', 1)[0]}:{praxis_version}"
    if praxis_image is not None:
        stack["praxis"] = {**stack["praxis"], "image": praxis_image}
    stack["simulator"] = {
        "name": get("platform.sim.name"),
        "image": get("platform.sim.image"),
        "inter_token_latency": get("platform.sim.inter_token_latency"),
    }
    return dict(
        namespace=get("multiturn.namespace"), connection=get("multiturn.connection"), stack=stack
    )


@main.command()
@deployment_options
@ci.safe_ci_entrypoint
def prepare(praxis_image, praxis_version):
    """Verify the existing stack, or provision missing application resources."""

    inputs = selected_inputs(praxis_image, praxis_version)
    lifecycle = config.project.get_config("multiturn.lifecycle")
    prepare_stack(**inputs, lifecycle=lifecycle)


def prepare_stack(*, namespace, connection, stack, lifecycle):
    """Coordinate standalone toolboxes, leaving reuse entirely read-only."""
    inputs = dict(namespace=namespace, connection=connection, stack=stack)
    if lifecycle == "provision":
        multiturn_praxis.run(**inputs)
        deploy_postgres.run(**multiturn_praxis.postgres_settings(**inputs))
        deploy_sim_command.run(
            namespace=namespace,
            model_name=connection["model"],
            **stack["simulator"],
            existing_policy="retain",
            wait_for_ready=False,
            resource_labels=multiturn_praxis.OWNER,
        )
        prepare_praxis.run(**inputs)
    elif lifecycle != "reuse":
        raise click.UsageError("multiturn.lifecycle must be reuse or provision")
    verify_praxis.run(**inputs)


@main.command()
@deployment_options
def render(praxis_image, praxis_version):
    """Print public manifests, including the file-backed ConfigMaps, without cluster access."""
    objects = multiturn_praxis.render_stack(**selected_inputs(praxis_image, praxis_version))
    click.echo(yaml.safe_dump_all(objects, sort_keys=False), nl=False)


def do_cleanup():
    click.echo("Nothing right now")

    return 0


@main.command()
@ci.safe_ci_entrypoint
def cleanup():
    """Retain the namespace, application, credentials and PVCs for the next run."""
    click.echo("Retention policy: keep the standalone stack and PVCs between runs.")
    do_cleanup()


if __name__ == "__main__":
    main()
