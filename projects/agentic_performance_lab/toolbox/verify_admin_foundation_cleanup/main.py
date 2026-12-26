"""Verify the Gateway and controller were removed while the shared CRD remains."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    CONTROLLER_CRD,
    gateway_release_objects,
    read_optional_resource,
    report_namespaces,
    require_approved_installation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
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
    cleanup_plan_report: str | Path,
    cleanup_report: str | Path,
) -> dict[str, Any]:
    """Verify the exact admin-foundation cleanup and persist its result."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    cleanup_plan_report = Path(cleanup_plan_report)
    cleanup_report = Path(cleanup_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind cleanup verification to the approved install report and target."""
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
    try:
        cleanup_plan = json.loads(args.cleanup_plan_report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdminFoundationError("could not read the cleanup plan report") from exc
    if not isinstance(cleanup_plan, dict):
        raise AdminFoundationError("cleanup plan does not match the approved installation")
    plan_target = cleanup_plan.get("target")
    if not isinstance(plan_target, dict):
        raise AdminFoundationError("cleanup plan has no validated target")
    if (
        cleanup_plan.get("schema") != "aharush-tandem/admin-foundation-cleanup/v1"
        or cleanup_plan.get("status") != "CLEANUP_READY"
        or cleanup_plan.get("installation_id") != ctx.install["installation_id"]
        or cleanup_plan.get("review_sha256") != args.review_sha256
        or cleanup_plan.get("infrastructure_namespaces") != namespaces
        or plan_target.get("api_server") != args.expected_api_server
        or plan_target.get("context") != args.target_context
        or plan_target.get("identity") != ctx.install["target"]["identity"]
    ):
        raise AdminFoundationError("cleanup plan does not match the approved installation")
    gateway_resources = cleanup_plan.get("gateway_release_resources")
    gateway_cluster_resources = cleanup_plan.get("gateway_cluster_scoped_resources")
    workspace_resources = cleanup_plan.get("workspace_release_resources", [])
    workspace_release = cleanup_plan.get("workspace_release")
    gateway_allowed_namespaces = {"", namespaces["gateway"], namespaces.get("run", "")}
    if not isinstance(gateway_resources, list) or any(
        not isinstance(resource, dict)
        or not isinstance(resource.get("kind"), str)
        or not isinstance(resource.get("name"), str)
        or not isinstance(resource.get("namespace", ""), str)
        or resource.get("namespace", "") not in gateway_allowed_namespaces
        for resource in gateway_resources
    ):
        raise AdminFoundationError("cleanup plan has no Gateway resource inventory")
    if not isinstance(gateway_cluster_resources, list) or any(
        not isinstance(resource, dict)
        or not isinstance(resource.get("kind"), str)
        or not isinstance(resource.get("name"), str)
        for resource in gateway_cluster_resources
    ):
        raise AdminFoundationError("cleanup plan has no Gateway cluster resource inventory")
    if not isinstance(workspace_resources, list) or any(
        not isinstance(resource, dict)
        or not isinstance(resource.get("kind"), str)
        or not isinstance(resource.get("name"), str)
        or not isinstance(resource.get("namespace", ""), str)
        or resource.get("namespace", "") not in {"", namespaces.get("run", "")}
        for resource in workspace_resources
    ):
        raise AdminFoundationError("cleanup plan has no valid workspace resource inventory")
    if workspace_release is not None and (
        "run" not in namespaces
        or workspace_release != f"{ctx.install['installation_id']}-workspace"
    ):
        raise AdminFoundationError("cleanup plan has an unexpected OpenShell workspace release")
    ctx.gateway_resources = gateway_resources
    ctx.gateway_cluster_resources = gateway_cluster_resources
    ctx.workspace_resources = workspace_resources
    ctx.workspace_release = workspace_release
    ctx.workspace_release_removed = workspace_release is None
    ctx.cleanup_plan = cleanup_plan


@task
def check_namespaces_removed(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Confirm all reviewed Forge namespaces are absent."""
    for namespace in ctx.namespaces.values():
        if read_optional_resource(ctx.oc, kind="namespace", name=namespace) is not None:
            raise AdminFoundationError(
                f"infrastructure namespace remains after cleanup: {namespace}"
            )
    return f"Infrastructure namespaces are absent: {', '.join(ctx.namespaces.values())}"


@task
def check_gateway_removed(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Confirm the reviewed Gateway release and its objects are absent."""
    release = f"{ctx.install['installation_id']}-os"
    resources = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=ctx.namespaces["gateway"],
        release=release,
        allowed_namespaces=frozenset((ctx.namespaces["gateway"], ctx.namespaces["run"])),
    )
    if resources:
        raise AdminFoundationError(f"OpenShell Gateway release remains after cleanup: {release}")
    for resource in ctx.gateway_resources:
        if (
            read_optional_resource(
                ctx.oc,
                kind=resource["kind"],
                name=resource["name"],
                namespace=resource.get("namespace") or None,
            )
            is not None
        ):
            raise AdminFoundationError(
                f"Gateway release resource remains after cleanup: {resource['kind']} {resource['name']}"
            )
    for resource in ctx.gateway_cluster_resources:
        if (
            read_optional_resource(
                ctx.oc,
                kind=resource["kind"],
                name=resource["name"],
            )
            is not None
        ):
            raise AdminFoundationError(
                f"Gateway cluster resource remains after cleanup: {resource['kind']} {resource['name']}"
            )
    return f"Gateway release {release} and its reviewed objects are absent"


@task
def check_workspace_removed(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Confirm the workspace release and namespace-scoped objects are gone."""
    if not ctx.workspace_release:
        return "No OpenShell workspace release was present in the installation report"
    remaining_release = gateway_release_objects(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        namespace=ctx.namespaces["run"],
        release=ctx.workspace_release,
    )
    if remaining_release:
        raise AdminFoundationError(f"OpenShell workspace release remains: {ctx.workspace_release}")
    for resource in ctx.workspace_resources:
        if (
            read_optional_resource(
                ctx.oc,
                kind=resource["kind"],
                name=resource["name"],
                namespace=resource.get("namespace") or None,
            )
            is not None
        ):
            raise AdminFoundationError(
                f"workspace chart resource remains: {resource['kind']} {resource['name']}"
            )
    ctx.workspace_release_removed = True
    return f"Workspace release {ctx.workspace_release} and its reviewed objects are absent"


@task
def check_controller_removed(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Confirm the reviewed controller objects are absent."""
    controller_resources = ctx.install["resource_names"]["controller_install"]
    for resource in controller_resources:
        if resource["kind"] in {"CustomResourceDefinition", "Namespace"}:
            continue
        existing = read_optional_resource(
            ctx.oc,
            kind=resource["kind"],
            name=resource["name"],
            namespace=resource.get("namespace") or None,
        )
        if existing is not None:
            raise AdminFoundationError(
                f"controller resource remains after cleanup: {resource['kind']} {resource['name']}"
            )
    return f"Reviewed controller objects are absent for {ctx.namespaces['controller']}"


@task
def check_shared_crd(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Retain an established shared CRD, or allow it to be absent after partial install."""
    crd = read_optional_resource(ctx.oc, kind="customresourcedefinition", name=CONTROLLER_CRD)
    if crd is None:
        if ctx.install.get("status") in {"INSTALLING", "NOT_READY"}:
            ctx.retained_shared_crd = {
                "name": CONTROLLER_CRD,
                "present": False,
                "established": False,
            }
            return f"Shared CRD {CONTROLLER_CRD} was absent after the interrupted install"
        raise AdminFoundationError("shared Sandbox CRD is absent after a completed install")
    established = any(
        condition.get("type") == "Established" and condition.get("status") == "True"
        for condition in crd.get("status", {}).get("conditions", [])
    )
    if not established:
        raise AdminFoundationError("shared Sandbox CRD is no longer Established")
    ctx.retained_shared_crd = {
        "name": CONTROLLER_CRD,
        "present": True,
        "established": established,
    }
    return f"Shared CRD {CONTROLLER_CRD} is established"


@task
def record_cleanup_result(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Write the verified cleanup result."""
    workspace_state = ctx.cleanup_plan.get("gateway_workspace_cleanup") or {}
    workspace_was_deployed = bool(
        ctx.workspace_resources
        or workspace_state.get("workspace_present")
        or workspace_state.get("sandbox_present")
    )
    status = (
        "CLEANED_BACKEND_SANDBOX_AND_FOUNDATION"
        if workspace_was_deployed
        else "CLEANED_ADMIN_FOUNDATION"
    )
    ctx.report = {
        "schema": "aharush-tandem/admin-foundation-cleanup/v1",
        "status": status,
        "installation_id": ctx.install["installation_id"],
        "review_sha256": args.review_sha256,
        "target": {
            "api_server": args.expected_api_server,
            "context": args.target_context,
            "identity": ctx.install["target"]["identity"],
        },
        "removed_namespaces": sorted(ctx.namespaces.values()),
        "gateway_release_removed": True,
        "workspace_release_removed": ctx.workspace_release_removed,
        "workspace_cleanup_preflight": ctx.cleanup_plan.get("gateway_workspace_cleanup"),
        "removed_controller_resources": [
            resource
            for resource in ctx.install["resource_names"]["controller_install"]
            if resource["kind"] not in {"CustomResourceDefinition", "Namespace"}
        ],
        "retained_shared_crd": ctx.retained_shared_crd,
    }
    _write_json(args.cleanup_report, ctx.report)
    return f"Verified cleanup; retained shared CRD {CONTROLLER_CRD}"


if __name__ == "__main__":
    run.main()
