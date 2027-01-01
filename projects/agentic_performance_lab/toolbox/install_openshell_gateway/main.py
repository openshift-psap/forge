"""Install the approved OpenShell Gateway release."""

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
    post_renderer: str | Path,
    review_report: str | Path,
    review_sha256: str,
) -> None:
    """Install the reviewed Helm release and wait for the OpenShell Gateway."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    chart = Path(chart)
    values = Path(values)
    post_renderer = Path(post_renderer)
    review_report = Path(review_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Check the approved Helm inputs and target."""
    ctx.oc, installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.review_report,
        review_sha256=args.review_sha256,
        namespace=args.namespace,
        namespace_role="gateway",
        inputs={
            "patched_gateway_chart": args.chart,
            "gateway_values": args.values,
            "gateway_post_renderer": args.post_renderer,
        },
    )
    if args.release != f"{installation_id}-os":
        raise AdminFoundationError("Gateway release does not match the reviewed installation")


@task
def install_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Install or upgrade the OpenShell Gateway Helm release."""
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
            "--post-renderer",
            str(args.post_renderer),
            "--wait",
            "--timeout",
            "10m",
        ],
        timeout=720,
        operation=f"Install Helm release {args.release} in namespace {args.namespace}",
    )
    _write_json(
        args.artifact_dir / "helm-release.json",
        {
            "kind": "HelmRelease",
            "name": args.release,
            "namespace": args.namespace,
            "result": "installed",
        },
    )
    return f"Installed OpenShell release {args.release} in {args.namespace}"


@task
def wait_for_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Wait for the Gateway StatefulSet to finish rolling out."""
    statefulset = f"{args.release}-openshell"
    _run(
        [
            *ctx.oc,
            "rollout",
            "status",
            f"statefulset/{statefulset}",
            "-n",
            args.namespace,
            "--timeout=600s",
        ],
        timeout=660,
        operation=f"Wait for StatefulSet/{statefulset} in namespace {args.namespace}",
    )
    return f"OpenShell Gateway {statefulset} is ready"


if __name__ == "__main__":
    run.main()
