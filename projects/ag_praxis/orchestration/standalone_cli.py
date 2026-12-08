"""Independent Forge lifecycle for the standalone multi-turn Praxis stack."""

import re
from pathlib import Path

import click
import yaml

from projects.ag_praxis.toolbox import multiturn_stack
from projects.core.library import ci, config, env, run


@click.group()
@ci.safe_ci_function
def main():
    """Prepare or retain the standalone application between benchmark runs."""
    env.init()
    run.init()
    config.init(Path(__file__).parent / "standalone", apply_cluster_config=False)


def deployment_options(command):
    command = click.option(
        "--templates-dir",
        type=click.Path(exists=True, file_okay=False, resolve_path=True),
        help="Use a reviewed directory containing the four application templates.",
    )(command)
    command = click.option("--praxis-image", help="Full pullable Praxis image, by tag or digest.")(
        command
    )
    return click.option(
        "--praxis-version", help="Exact image tag in the configured Praxis repository."
    )(command)


def selected_inputs(praxis_image, praxis_version, templates_dir):
    get = config.project.get_config
    stack = dict(get("multiturn.stack"))
    if praxis_image is not None and praxis_version is not None:
        raise click.UsageError("Choose either --praxis-version or --praxis-image")
    if praxis_version is not None:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", praxis_version):
            raise click.UsageError("--praxis-version takes an exact container image tag")
        configured = stack.get("praxis_image")
        if not configured:
            raise click.UsageError("Set multiturn.stack.praxis_image or supply --praxis-image")
        path, slash, last = configured.split("@", 1)[0].rpartition("/")
        praxis_image = f"{path}{slash}{last.split(':', 1)[0]}:{praxis_version}"
    if praxis_image is not None:
        stack["praxis_image"] = praxis_image
    if templates_dir is not None:
        stack["templates_dir"] = templates_dir
    return dict(
        namespace=get("test.namespace"), connection=get("multiturn.connection"), stack=stack
    )


@main.command()
@deployment_options
@ci.safe_ci_entrypoint
def prepare(praxis_image, praxis_version, templates_dir):
    """Verify the existing stack, or provision missing application resources."""
    multiturn_stack.prepare(
        **selected_inputs(praxis_image, praxis_version, templates_dir),
        lifecycle=config.project.get_config("multiturn.lifecycle"),
    )


@main.command()
@deployment_options
def render(praxis_image, praxis_version, templates_dir):
    """Print the public manifests for this prepare configuration without cluster access."""
    objects = multiturn_stack.render_stack(
        **selected_inputs(praxis_image, praxis_version, templates_dir)
    )
    click.echo(yaml.safe_dump_all(objects, sort_keys=False), nl=False)


@main.command()
@ci.safe_ci_entrypoint
def cleanup():
    """Retain the namespace, application, credentials and PVCs for the next run."""
    click.echo("Retention policy: keep the standalone stack and PVCs between runs.")


if __name__ == "__main__":
    main()
