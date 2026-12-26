"""Remove the reviewed Agent Sandbox controller objects and its namespace."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    CONTROLLER_CRD,
    can_delete,
    delete_owned_resource,
    report_namespaces,
    require_approved_installation,
    require_installation_ownership,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import _write_json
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
    install_report: str | Path,
    review_sha256: str,
) -> None:
    """Delete installation-owned controller objects while retaining the shared CRD."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Verify the controller namespace and resource inventory from the install report."""
    namespaces = report_namespaces(args.install_report)
    if args.namespace != namespaces["controller"]:
        raise RuntimeError("controller namespace does not match the install report")
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces={"controller": args.namespace},
    )
    inventory = ctx.install["resource_names"]["controller_install"]
    crds = [resource for resource in inventory if resource["kind"] == "CustomResourceDefinition"]
    if len(crds) != 1 or crds[0]["name"] != CONTROLLER_CRD:
        raise RuntimeError("controller cleanup inventory does not contain the expected shared CRD")
    ctx.resources = sorted(
        (
            resource
            for resource in inventory
            if resource["kind"] not in {"CustomResourceDefinition", "Namespace"}
        ),
        key=_delete_priority,
    )


@task
def verify_controller_ownership(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Check ownership and permissions before deleting any controller objects."""
    installation_id = ctx.install["installation_id"]
    existing_namespace = require_installation_ownership(
        ctx.oc,
        kind="Namespace",
        name=args.namespace,
        namespace=None,
        installation_id=installation_id,
    )
    if existing_namespace is not None:
        can_delete(ctx.oc, kind="Namespace")

    for resource in ctx.resources:
        resource_namespace = resource.get("namespace") or None
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource_namespace,
            installation_id=installation_id,
        )
        can_delete(ctx.oc, kind=resource["kind"], namespace=resource_namespace)
    return f"Checked ownership and delete permissions for the controller in {args.namespace}"


@task
def remove_controller_resources(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Remove the reviewed controller workload and RBAC."""
    results = [
        delete_owned_resource(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource.get("namespace") or None,
            installation_id=ctx.install["installation_id"],
        )
        for resource in ctx.resources
    ]
    _write_json(args.artifact_dir / "controller-resources.json", {"resources": results})
    return f"Verified {len(results)} reviewed controller objects are absent"


@task
def delete_controller_namespace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Delete the reviewed controller namespace after the controller objects."""
    result = delete_owned_resource(
        ctx.oc,
        kind="Namespace",
        name=args.namespace,
        namespace=None,
        installation_id=ctx.install["installation_id"],
    )
    _write_json(args.artifact_dir / "controller-namespace.json", dict(result))
    return f"Controller namespace {args.namespace}: {result['result']}"


def _delete_priority(resource: dict[str, str]) -> tuple[int, str, str]:
    priorities = {
        "Deployment": 0,
        "StatefulSet": 0,
        "DaemonSet": 0,
        "RoleBinding": 1,
        "ClusterRoleBinding": 1,
        "Role": 2,
        "ClusterRole": 2,
        "ServiceAccount": 3,
    }
    return priorities.get(resource["kind"], 4), resource.get("namespace", ""), resource["name"]


if __name__ == "__main__":
    run.main()
