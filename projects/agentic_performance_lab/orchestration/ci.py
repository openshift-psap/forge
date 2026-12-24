#!/usr/bin/env python3
"""FORGE command for installing the Agent Sandbox and OpenShell foundation."""

from __future__ import annotations

import pathlib
import sys
import types
from pathlib import Path

import click

FORGE_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(FORGE_ROOT) not in sys.path:
    sys.path.insert(0, str(FORGE_ROOT))

from projects.core.library import ci as ci_lib  # noqa: E402
from projects.core.library import config, env, run  # noqa: E402


def _init(variables: dict[str, object]) -> None:
    env.init()
    run.init()
    if variables:
        config.write_variables_override(presets=[], variables_dict=variables)
    # Cluster configuration discovery uses the ambient kube context. This command
    # takes its target explicitly and must not make any implicit cluster calls.
    config.init(pathlib.Path(__file__).parent, apply_cluster_config=False)


@click.group(cls=ci_lib.HelpfulGroup)
@click.option("--target-kubeconfig", type=click.Path(path_type=Path))
@click.option("--target-context")
@click.option("--target-api-server")
@click.pass_context
@ci_lib.safe_ci_function
def main(ctx, target_kubeconfig, target_context, target_api_server):
    """Install and verify the first Agent Sandbox and OpenShell checkpoint."""
    ctx.ensure_object(types.SimpleNamespace)
    target_values = (target_kubeconfig, target_context, target_api_server)
    if any(value is not None for value in target_values) and not all(
        value is not None for value in target_values
    ):
        raise click.UsageError(
            "--target-kubeconfig, --target-context and --target-api-server must be supplied together"
        )

    variables: dict[str, object] = {}
    if all(value is not None for value in target_values):
        if not target_kubeconfig.is_absolute():
            raise click.UsageError("--target-kubeconfig must be an absolute path")
        variables = {
            "target.kubeconfig": str(target_kubeconfig),
            "target.context": target_context,
            "target.expected_api_server": target_api_server,
        }
    _init(variables)


@main.command()
@click.option("--review-sha256", help="Approved SHA-256 from a prior render-only foundation plan.")
@click.pass_context
@ci_lib.safe_ci_entrypoint
def prepare(ctx, review_sha256):
    """Install and verify only Agent Sandbox and OpenShell Gateway."""
    from projects.agentic_performance_lab.orchestration.prepare_phase import run as run_prepare

    return run_prepare(review_sha256=review_sha256)


if __name__ == "__main__":
    main()
