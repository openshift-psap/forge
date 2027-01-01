"""Uninstall the OpenShell workspace chart owned by the reviewed installation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    gateway_release_objects,
    report_namespaces,
    require_approved_installation,
    require_helm_release_ownership,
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
    install_report: str | Path,
    review_sha256: str,
) -> None:
    """Remove the exact reviewed workspace chart release."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_installation(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the workspace release to the successful installation report."""
    namespaces = report_namespaces(args.install_report)
    if "run" not in namespaces or args.namespace != namespaces["run"]:
        raise AdminFoundationError("workspace namespace does not match the install report")
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces=namespaces,
    )
    expected_release = ctx.install.get("workspace_release")
    if (
        args.release != expected_release
        or expected_release != f"{ctx.install['installation_id']}-workspace"
    ):
        raise AdminFoundationError("workspace release does not match the install report")
    ctx.resources = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=args.namespace,
        release=args.release,
    )


@task
def uninstall_workspace_chart(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Uninstall the reviewed Helm release after checking its ownership metadata."""
    for resource in ctx.resources:
        require_helm_release_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource["namespace"],
            release=args.release,
            release_namespace=args.namespace,
        )
    result = "already_absent"
    if ctx.resources:
        _run(
            [
                "helm",
                "--kubeconfig",
                str(args.kubeconfig),
                "--kube-context",
                args.target_context,
                "uninstall",
                args.release,
                "--namespace",
                args.namespace,
                "--wait",
                "--timeout",
                "5m",
            ],
            timeout=360,
            operation=f"Uninstall OpenShell workspace release {args.release} in {args.namespace}",
        )
        result = "uninstalled"
    _write_json(
        args.artifact_dir / "workspace-release.json",
        {
            "kind": "HelmRelease",
            "name": args.release,
            "namespace": args.namespace,
            "result": result,
        },
    )
    return f"Workspace release {args.release}: {result}"


if __name__ == "__main__":
    run.main()
