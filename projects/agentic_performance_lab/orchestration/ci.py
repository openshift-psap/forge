#!/usr/bin/env python3
"""FORGE commands for installing and cleaning the Agent Sandbox/OpenShell foundation."""

from __future__ import annotations

import pathlib
import sys
import types
from pathlib import Path

import click

FORGE_ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(FORGE_ROOT) not in sys.path:
    sys.path.insert(0, str(FORGE_ROOT))

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (  # noqa: E402
    AdminFoundationError,
    validate_api_server,
)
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


def _validate_target_api_server(
    _context: click.Context, _parameter: click.Parameter, value: str | None
) -> str | None:
    if value is not None:
        try:
            validate_api_server(value)
        except AdminFoundationError as exc:
            raise click.BadParameter(str(exc)) from None
    return value


@click.group(cls=ci_lib.HelpfulGroup)
@click.option("--target-kubeconfig", type=click.Path(path_type=Path))
@click.option("--target-context")
@click.option("--target-api-server", callback=_validate_target_api_server)
@click.pass_context
@ci_lib.safe_ci_function
def main(ctx, target_kubeconfig, target_context, target_api_server):
    """Install or clean the first Agent Sandbox and OpenShell checkpoint."""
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


@main.command()
@click.option(
    "--install-report",
    required=True,
    type=click.Path(path_type=Path, exists=True, file_okay=True, dir_okay=False, resolve_path=True),
    help="Successful admin-foundation readiness report produced by prepare.",
)
@click.option(
    "--review-sha256",
    required=True,
    help="The SHA-256 install review from the matching successful prepare run.",
)
@click.pass_context
@ci_lib.safe_ci_entrypoint
def cleanup(ctx, install_report, review_sha256):
    """Remove the reviewed foundation while retaining its shared Sandbox CRD."""
    from projects.agentic_performance_lab.orchestration.cleanup_phase import run as run_cleanup

    return run_cleanup(install_report=install_report, review_sha256=review_sha256)


if __name__ == "__main__":
    main()
