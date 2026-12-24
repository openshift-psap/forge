"""Uninstall the exact reviewed OpenShell Gateway Helm release."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    CONTROLLER_CRD,
    can_delete,
    gateway_cluster_resources,
    gateway_release_objects,
    report_namespaces,
    require_approved_installation,
    require_installation_ownership,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import _run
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
    """Uninstall one approved OpenShell Gateway release."""
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Verify the installed release, namespace, review hash, and explicit target."""
    namespaces = report_namespaces(args.install_report)
    if args.namespace != namespaces["gateway"]:
        raise RuntimeError("Gateway namespace does not match the install report")
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces={"gateway": args.namespace},
    )
    expected_release = f"{ctx.install['installation_id']}-os"
    if args.release != expected_release:
        raise RuntimeError("Gateway release does not match the install report")
    ctx.release = expected_release
    ctx.resources = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=args.namespace,
        release=ctx.release,
    )
    ctx.cluster_resources = gateway_cluster_resources(ctx.install)


@task
def uninstall_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Uninstall only this Forge-owned Helm release; succeed if already absent."""
    for resource in ctx.cluster_resources:
        existing = require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=None,
            installation_id=ctx.install["installation_id"],
        )
        if existing is not None:
            can_delete(ctx.oc, kind=resource["kind"])

    for resource in ctx.resources:
        if resource["kind"] == "CustomResourceDefinition":
            if resource["name"] != CONTROLLER_CRD:
                raise RuntimeError(
                    "refusing to remove an unexpected shared CustomResourceDefinition"
                )
            continue
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource.get("namespace") or None,
            installation_id=ctx.install["installation_id"],
        )

    if not ctx.resources:
        result = f"OpenShell Gateway release {ctx.release} was already absent"
    else:
        _run(
            [
                "helm",
                "--kubeconfig",
                str(args.kubeconfig),
                "--kube-context",
                args.target_context,
                "uninstall",
                ctx.release,
                "--namespace",
                args.namespace,
                "--wait",
                "--timeout",
                "10m",
            ],
            timeout=720,
        )
        result = f"Uninstalled OpenShell Gateway release {ctx.release}"

    removed_cluster_resources = []
    for resource in ctx.cluster_resources:
        existing = require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=None,
            installation_id=ctx.install["installation_id"],
        )
        if existing is None:
            continue
        can_delete(ctx.oc, kind=resource["kind"])
        _run(
            [
                *ctx.oc,
                "delete",
                resource["kind"],
                resource["name"],
                "--ignore-not-found=true",
                "--wait=true",
                "--timeout=180s",
            ],
            timeout=240,
        )
        removed_cluster_resources.append(f"{resource['kind']}/{resource['name']}")
    if removed_cluster_resources:
        return f"{result}; removed leftover {', '.join(removed_cluster_resources)}"
    return result


if __name__ == "__main__":
    run.main()
