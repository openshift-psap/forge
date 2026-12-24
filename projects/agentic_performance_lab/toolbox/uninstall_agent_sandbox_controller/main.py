"""Remove the reviewed Agent Sandbox controller objects and its namespace."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    CONTROLLER_CRD,
    can_delete,
    read_optional_resource,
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
    install_report: str | Path,
    review_sha256: str,
) -> None:
    """Delete installation-owned controller objects while retaining the shared CRD."""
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
    ctx.resources = ctx.install["resource_names"]["controller_install"]
    crds = [
        resource for resource in ctx.resources if resource["kind"] == "CustomResourceDefinition"
    ]
    if len(crds) != 1 or crds[0]["name"] != CONTROLLER_CRD:
        raise RuntimeError("controller cleanup inventory does not contain the expected shared CRD")


@task
def remove_controller_resources(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Delete only labeled controller objects, then delete its owned namespace last."""
    namespace_resource = next(
        resource for resource in ctx.resources if resource["kind"] == "Namespace"
    )
    controller_namespace = namespace_resource["name"]
    existing_namespace = read_optional_resource(ctx.oc, kind="namespace", name=controller_namespace)
    if existing_namespace is not None:
        labels = existing_namespace.get("metadata", {}).get("labels") or {}
        if labels.get("forge.openshift.io/installation") != ctx.install["installation_id"]:
            raise RuntimeError(f"refusing to delete unowned namespace {controller_namespace}")
        can_delete(ctx.oc, kind="Namespace")

    resources = [
        resource
        for resource in ctx.resources
        if resource["kind"] not in {"CustomResourceDefinition", "Namespace"}
    ]
    for resource in resources:
        resource_namespace = resource.get("namespace") or None
        require_installation_ownership(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource_namespace,
            installation_id=ctx.install["installation_id"],
        )
        can_delete(ctx.oc, kind=resource["kind"], namespace=resource_namespace)

    resources.sort(key=_delete_priority)
    for resource in resources:
        resource_namespace = resource.get("namespace") or None
        command = [*ctx.oc, "delete", resource["kind"], resource["name"]]
        if resource_namespace:
            command.extend(("-n", resource_namespace))
        command.extend(("--ignore-not-found=true", "--wait=true", "--timeout=180s"))
        _run(command, timeout=240)

    if existing_namespace is not None:
        _run(
            [
                *ctx.oc,
                "delete",
                "namespace",
                controller_namespace,
                "--ignore-not-found=true",
                "--wait=true",
                "--timeout=180s",
            ],
            timeout=240,
        )
    if read_optional_resource(ctx.oc, kind="namespace", name=controller_namespace) is not None:
        raise RuntimeError(
            f"controller namespace still exists after deletion: {controller_namespace}"
        )
    return (
        f"Removed controller resources and namespace {controller_namespace}; "
        f"retained {CONTROLLER_CRD}"
    )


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
