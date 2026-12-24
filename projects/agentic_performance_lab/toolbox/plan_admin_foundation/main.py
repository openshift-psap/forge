"""Render and preflight the Agent Sandbox and OpenShell foundation plan."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    foundation,
    plan,
    validation,
)
from projects.core.dsl import entrypoint, execute_tasks, task


@entrypoint
def run(
    *,
    kubeconfig: str | Path,
    target_context: str,
    expected_api_server: str,
    assets_dir: str | Path,
    output_dir: str | Path,
    configuration: dict[str, Any],
    apply: bool = False,
    review_sha256: str | None = None,
    allow_auto_apply: bool = False,
) -> dict[str, Any]:
    """Render the reviewed manifests and preflight permissions for the explicit target."""
    validation.validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    assets_dir = Path(assets_dir)
    output_dir = Path(output_dir)
    configuration = validation.validate_configuration(configuration)
    return execute_tasks(locals()).plan.report


@task
def verify_target(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Validate the explicit target and infrastructure namespace ownership."""
    ctx.target = validation.preflight_target(
        arguments=foundation.AdminInstallArguments(
            kubeconfig=args.kubeconfig,
            context=args.target_context,
            expected_api_server=args.expected_api_server,
            assets_dir=args.assets_dir,
            output_dir=args.output_dir,
            apply=args.apply,
            review_sha256=args.review_sha256,
        ),
        configuration=args.configuration,
    )
    return f"Verified target {ctx.target.target_server} as {ctx.target.target_identity}"


@task
def render_install_plan(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Render the controller, namespace, and Gateway manifests from pinned inputs."""
    ctx.plan = plan.render_install_plan(ctx.target)
    return f"Rendered install plan {ctx.plan.report['review_sha256']}"


@task
def verify_install_permissions(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Check rendered permissions and verify the target-bound review hash."""
    ctx.plan = plan.verify_install_plan(ctx.plan, allow_auto_apply=args.allow_auto_apply)
    return f"Install plan verified: {ctx.plan.report['status']}"


if __name__ == "__main__":
    run.main()
