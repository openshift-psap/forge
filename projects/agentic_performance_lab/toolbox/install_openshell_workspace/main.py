"""Install the reviewed OpenShell workspace chart in the run namespace."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.approval import (
    require_approved_inputs,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _run,
    _write_json,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    validate_api_server,
)
from projects.core.dsl import entrypoint, execute_tasks, task


@entrypoint
def run(
    *,
    kubeconfig: str | Path,
    target_context: str,
    expected_api_server: str,
    namespace: str,
    release: str,
    chart: str | Path,
    values: str | Path,
    review_report: str | Path,
    review_sha256: str,
) -> None:
    """Install the exact workspace chart reviewed by the foundation planner."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    chart = Path(chart)
    values = Path(values)
    review_report = Path(review_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Check the reviewed workspace chart inputs, run namespace, and release name."""
    ctx.oc, installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.review_report,
        review_sha256=args.review_sha256,
        namespace=args.namespace,
        namespace_role="run",
        inputs={
            "openshell_workspace_chart": args.chart,
            "workspace_values": args.values,
        },
    )
    expected_release = f"{installation_id}-workspace"
    if args.release != expected_release:
        raise AdminFoundationError("workspace release does not match the reviewed installation")


@task
def install_workspace_chart(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Install the dedicated Workspace RBAC and NetworkPolicy chart release."""
    _run(
        [
            "helm",
            "--kubeconfig",
            str(args.kubeconfig),
            "--kube-context",
            args.target_context,
            "upgrade",
            "--install",
            args.release,
            str(args.chart),
            "--namespace",
            args.namespace,
            "--values",
            str(args.values),
            "--wait",
            "--timeout",
            "5m",
        ],
        timeout=360,
        operation=f"Install OpenShell workspace release {args.release} in {args.namespace}",
    )
    _write_json(
        args.artifact_dir / "workspace-release.json",
        {"kind": "HelmRelease", "name": args.release, "namespace": args.namespace},
    )
    return f"Installed workspace release {args.release} in {args.namespace}"


if __name__ == "__main__":
    run.main()
