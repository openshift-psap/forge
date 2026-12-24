"""Review the exact admin-foundation objects and permissions before cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    CONTROLLER_CRD,
    can_delete,
    gateway_cluster_resources,
    gateway_release_objects,
    report_namespaces,
    require_approved_installation,
    require_installation_ownership,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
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
    install_report: str | Path,
    review_sha256: str,
    output_report: str | Path,
) -> dict[str, Any]:
    """Preflight cleanup against the successful installation report."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    output_report = Path(output_report)
    return execute_tasks(locals()).report


@task
def verify_installation(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the cleanup plan to the reviewed installation and explicit target."""
    ctx.install_report = args.install_report
    namespaces = report_namespaces(args.install_report)
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces=namespaces,
    )
    ctx.namespaces = namespaces
    ctx.installation_id = ctx.install["installation_id"]
    ctx.release = f"{ctx.installation_id}-os"


@task
def inspect_gateway_release(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Read only the exact Forge Helm release and validate its live resource ownership."""
    resources = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=ctx.namespaces["gateway"],
        release=ctx.release,
    )
    for resource in resources:
        kind = resource["kind"]
        if kind == "CustomResourceDefinition":
            continue
        namespace = resource["namespace"] or None
        require_installation_ownership(
            ctx.oc,
            kind=kind,
            name=resource["name"],
            namespace=namespace,
            installation_id=ctx.installation_id,
        )
    ctx.gateway_resources = resources
    return f"Inspected Helm release {ctx.release} ({len(resources)} recorded objects)"


@task
def check_controller_resources(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Validate controller resource ownership and preflight all required delete rights."""
    resource_names = ctx.install["resource_names"]
    controller_resources = resource_names["controller_install"]
    permissions: set[tuple[str, str | None]] = set()
    for resource in controller_resources:
        kind = resource["kind"]
        if kind == "CustomResourceDefinition":
            continue
        namespace = resource.get("namespace") or None
        require_installation_ownership(
            ctx.oc,
            kind=kind,
            name=resource["name"],
            namespace=namespace,
            installation_id=ctx.installation_id,
        )
        permissions.add((kind, namespace))

    for resource in ctx.gateway_resources:
        if resource["kind"] == "CustomResourceDefinition":
            continue
        permissions.add((resource["kind"], resource.get("namespace") or None))
    ctx.gateway_cluster_resources = gateway_cluster_resources(ctx.install)
    for resource in ctx.gateway_cluster_resources:
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=None,
            installation_id=ctx.installation_id,
        )
        permissions.add((resource["kind"], None))
    hook_resources = [
        resource
        for scope in ("cluster_scoped", "namespaced")
        for resource in ctx.install["resource_names"][scope]
        if resource.get("helm_hook")
    ]
    for resource in hook_resources:
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource.get("namespace") or None,
            installation_id=ctx.installation_id,
        )
        permissions.add((resource["kind"], resource.get("namespace") or None))
    permissions.add(("Secret", ctx.namespaces["gateway"]))
    permissions.update(("Namespace", None) for _ in ctx.namespaces.values())
    for kind, namespace in sorted(permissions, key=lambda item: (item[0], item[1] or "")):
        can_delete(ctx.oc, kind=kind, namespace=namespace)

    ctx.controller_resources = controller_resources
    ctx.hook_resources = hook_resources
    return "Controller object ownership and cleanup permissions are ready"


@task
def record_cleanup_plan(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Write a secret-free inventory of the planned cleanup and shared CRD retention."""
    retained = [
        {"kind": "CustomResourceDefinition", "name": CONTROLLER_CRD, "reason": "shared cluster API"}
    ]
    ctx.report = {
        "schema": "aharush-tandem/admin-foundation-cleanup/v1",
        "status": "CLEANUP_READY",
        "installation_id": ctx.installation_id,
        "review_sha256": args.review_sha256,
        "target": {
            "api_server": args.expected_api_server,
            "context": args.target_context,
            "identity": ctx.install["target"]["identity"],
        },
        "infrastructure_namespaces": ctx.namespaces,
        "gateway_release": ctx.release,
        "controller_resources": [
            resource
            for resource in ctx.controller_resources
            if resource["kind"] != "CustomResourceDefinition"
        ],
        "controller_resource_count": sum(
            resource["kind"] != "CustomResourceDefinition" for resource in ctx.controller_resources
        ),
        "gateway_release_resource_count": len(ctx.gateway_resources),
        "gateway_release_resources": ctx.gateway_resources,
        "gateway_cluster_scoped_resource_count": len(ctx.gateway_cluster_resources),
        "gateway_cluster_scoped_resources": ctx.gateway_cluster_resources,
        "gateway_secret_scope": "removed with the dedicated Gateway namespace",
        "helm_hook_resources": ctx.hook_resources,
        "namespaces_to_remove": sorted(ctx.namespaces.values()),
        "retained_cluster_resources": retained,
    }
    _write_json(args.output_report, ctx.report)
    return "Admin-foundation cleanup plan passed ownership and permission checks"


if __name__ == "__main__":
    run.main()
