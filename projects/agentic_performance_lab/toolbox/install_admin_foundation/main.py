"""Forge toolbox for installing and checking the admin foundation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from projects.agentic_performance_lab.toolbox.install_admin_foundation import (
    foundation,
    install,
    plan,
    readiness,
    validation,
)
from projects.core.dsl import entrypoint, execute_tasks, task


@entrypoint
def run(
    *,
    kubeconfig: Path,
    target_context: str,
    expected_api_server: str,
    assets_dir: Path,
    output_dir: Path,
    configuration: dict[str, Any],
    apply: bool = True,
    review_sha256: str | None = None,
    allow_auto_apply: bool = False,
) -> SimpleNamespace:
    """Install and verify the controller and Gateway using the explicit target."""
    configuration = validation.validate_configuration(configuration)
    return execute_tasks(locals())


@task
def verify_target(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Validate deployment settings and the explicit target identity."""
    arguments = foundation.AdminInstallArguments(
        kubeconfig=args.kubeconfig,
        context=args.target_context,
        expected_api_server=args.expected_api_server,
        assets_dir=args.assets_dir,
        output_dir=args.output_dir,
        apply=args.apply,
        review_sha256=args.review_sha256,
    )
    ctx.target = validation.preflight_target(
        arguments=arguments,
        configuration=args.configuration,
    )
    return f"Verified target {ctx.target.target_server} as {ctx.target.target_identity}"


@task
def render_install_plan(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Fetch pinned assets and render the controller and Gateway manifests."""
    ctx.plan = plan.render_install_plan(ctx.target)
    return f"Rendered install plan {ctx.plan.report['review_sha256']}"


@task
def verify_install_permissions(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Check rendered-resource permissions and the target-bound review hash."""
    ctx.plan = plan.verify_install_plan(
        ctx.plan,
        allow_auto_apply=args.allow_auto_apply,
    )
    ctx.report = ctx.plan.report
    return f"Install plan verified: {ctx.report['status']}"


@task
def install_controller(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Install Agent Sandbox and wait for its CRD and controller."""
    if not args.apply:
        return "Apply disabled; controller install skipped"
    install.apply_controller(ctx.plan)
    return "Agent Sandbox CRD and controller are ready"


@task
def create_gateway_namespace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Create the owned namespace used by the Gateway checkpoint."""
    if not args.apply:
        return "Apply disabled; namespace creation skipped"
    install.apply_foundation_namespaces(ctx.plan)
    return "Gateway namespace is ready"


@task
def install_openshell_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Install OpenShell and wait for its Gateway StatefulSet."""
    if not args.apply:
        return "Apply disabled; Gateway installation skipped"
    install.install_gateway(ctx.plan)
    return "OpenShell Gateway is ready"


@task
def verify_admin_foundation(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Verify the CRD, controller, endpoint, and generated TLS certificates."""
    if args.apply:
        verification = readiness.verify_foundation_readiness(ctx.plan)
        ctx.report = readiness.mark_foundation_ready(ctx.plan, verification)
    return f"Admin foundation status: {ctx.report['status']}"


if __name__ == "__main__":
    run.main()
