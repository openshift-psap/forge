"""Delete one empty, installation-owned OpenShell workspace through the Gateway."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    report_namespaces,
    require_approved_installation,
    verify_install_report_inputs,
)
from projects.agentic_performance_lab.toolbox.openshell_gateway_client import (
    authenticated_gateway,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _write_json,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    validate_api_server,
)
from projects.core.dsl import entrypoint, execute_tasks, retry, task

INSTALLATION_LABEL = "forge.openshift.io/installation"


@entrypoint
def run(
    *,
    kubeconfig: str | Path,
    target_context: str,
    expected_api_server: str,
    gateway_client_config: str | Path,
    runtime_workloads: str | Path,
    install_report: str | Path,
    review_sha256: str,
) -> dict[str, str]:
    """Remove the empty, reviewed OpenShell workspace and wait for confirmation."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind workspace deletion to the successful report, its hashed inputs, and target."""
    ctx.namespaces = report_namespaces(args.install_report)
    if "run" not in ctx.namespaces:
        raise AdminFoundationError("install report does not include the OpenShell run namespace")
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces=ctx.namespaces,
    )
    verify_install_report_inputs(
        ctx.install,
        {
            "gateway_client_config": args.gateway_client_config,
            "runtime_workloads": args.runtime_workloads,
        },
    )
    try:
        ctx.gateway_config = json.loads(args.gateway_client_config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdminFoundationError("reviewed Gateway settings are invalid") from exc


@task
def delete_empty_workspace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Request deletion only after confirming the workspace contains no sandboxes."""
    auth = ctx.gateway_config
    result = "already_absent"
    with authenticated_gateway(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        gateway_namespace=auth["gateway_namespace"],
        gateway_service=auth["gateway_service"],
        gateway_service_port=auth["gateway_service_port"],
        operator_secret=auth["operator_secret"],
    ) as gateway:
        workspace = next(
            (item for item in gateway.workspace.list_all() if item.name == auth["workspace"]),
            None,
        )
        if workspace is not None:
            if workspace.labels.get(INSTALLATION_LABEL) != ctx.install["installation_id"]:
                raise AdminFoundationError(
                    "refusing to delete an OpenShell workspace owned elsewhere"
                )
            if gateway.sandbox.list_all(workspace=auth["workspace"]):
                raise AdminFoundationError("OpenShell workspace still contains sandboxes")
            gateway.workspace.delete(auth["workspace"], allow_missing=True)
            result = "delete_requested"
    ctx.deletion_result = result
    return f"OpenShell workspace {auth['workspace']}: {result}"


@retry(attempts=90, delay=2)
@task
def wait_for_workspace_deletion(
    args: SimpleNamespace, ctx: SimpleNamespace
) -> bool | tuple[bool, str]:
    """Wait for Gateway confirmation that the owned workspace is absent."""
    auth = ctx.gateway_config
    with authenticated_gateway(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        gateway_namespace=auth["gateway_namespace"],
        gateway_service=auth["gateway_service"],
        gateway_service_port=auth["gateway_service_port"],
        operator_secret=auth["operator_secret"],
    ) as gateway:
        if any(item.name == auth["workspace"] for item in gateway.workspace.list_all()):
            return False, "OpenShell workspace still exists after delete request"
    if ctx.deletion_result == "delete_requested":
        ctx.deletion_result = "deleted"
    return True


@task
def record_workspace_deletion(args: SimpleNamespace, ctx: SimpleNamespace) -> dict[str, str]:
    """Write secret-free evidence after the Gateway confirms workspace deletion."""
    auth = ctx.gateway_config
    evidence = {"name": auth["workspace"], "result": ctx.deletion_result}
    _write_json(args.artifact_dir / "openshell-workspace-deletion.json", evidence)
    ctx.report = evidence
    return evidence


if __name__ == "__main__":
    run.main()
