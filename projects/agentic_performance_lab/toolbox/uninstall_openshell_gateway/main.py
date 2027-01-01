"""Uninstall the exact reviewed OpenShell Gateway Helm release."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    can_delete,
    delete_owned_resource,
    gateway_cluster_resources,
    gateway_release_objects,
    report_namespaces,
    require_approved_installation,
    require_installation_ownership,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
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
    """Uninstall one approved OpenShell release and remove its leftover cluster objects."""
    validate_api_server(expected_api_server)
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
        namespaces=namespaces,
    )
    ctx.namespaces = namespaces
    expected_release = f"{ctx.install['installation_id']}-os"
    if args.release != expected_release:
        raise RuntimeError("Gateway release does not match the install report")
    ctx.release = expected_release
    ctx.resources = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=args.namespace,
        release=ctx.release,
        allowed_namespaces=frozenset((namespaces["gateway"], namespaces["run"])),
    )
    ctx.cluster_resources = gateway_cluster_resources(ctx.install)


@task
def verify_gateway_ownership(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Check ownership of the installed Gateway objects before any deletion."""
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
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource.get("namespace") or None,
            installation_id=ctx.install["installation_id"],
        )
    return f"Checked ownership of resources for Helm release {ctx.release} in {args.namespace}"


@task
def uninstall_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Uninstall the reviewed Helm release."""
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
                ctx.release,
                "--namespace",
                args.namespace,
                "--wait",
                "--timeout",
                "10m",
            ],
            timeout=720,
            operation=f"Uninstall Helm release {ctx.release} in namespace {args.namespace}",
        )
        result = "uninstalled"
    _write_json(
        args.artifact_dir / "helm-release.json",
        {
            "kind": "HelmRelease",
            "name": ctx.release,
            "namespace": args.namespace,
            "result": result,
        },
    )
    return f"Helm release {ctx.release} in {args.namespace}: {result}"


@task
def remove_gateway_cluster_resources(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Remove reviewed cluster objects left by the Gateway release."""
    results = [
        delete_owned_resource(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=None,
            installation_id=ctx.install["installation_id"],
        )
        for resource in ctx.cluster_resources
    ]
    _write_json(args.artifact_dir / "gateway-cluster-resources.json", {"resources": results})
    return f"Verified {len(results)} reviewed Gateway cluster objects are absent"


if __name__ == "__main__":
    run.main()
