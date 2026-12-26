"""Delete one owned backend sandbox through the authenticated OpenShell Gateway."""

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
from projects.core.dsl import entrypoint, execute_tasks, task

INSTALLATION_LABEL = "forge.openshift.io/installation"
COMPONENT_LABEL = "forge.openshift.io/component"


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
    """Delete the reviewed backend Sandbox and wait for Gateway confirmation."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the sandbox deletion to the successful install, namespace, and target."""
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
        ctx.backend = json.loads(args.runtime_workloads.read_text(encoding="utf-8"))[
            "backend_sandbox"
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError("reviewed backend sandbox settings are invalid") from exc


@task
def delete_sandbox(args: SimpleNamespace, ctx: SimpleNamespace) -> dict[str, str]:
    """Delete only the installation-owned backend sandbox and wait until absent."""
    auth = ctx.gateway_config
    backend = ctx.backend
    result = "already_absent"
    sandbox_id: str | None = None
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
                    "refusing to clean an OpenShell workspace owned elsewhere"
                )
            sandboxes = gateway.sandbox.list_all(workspace=auth["workspace"])
            if any(item.name != backend["name"] for item in sandboxes):
                raise AdminFoundationError("OpenShell workspace contains an unexpected sandbox")
            sandbox = next((item for item in sandboxes if item.name == backend["name"]), None)
            if sandbox is not None:
                if (
                    sandbox.labels.get(INSTALLATION_LABEL) != ctx.install["installation_id"]
                    or sandbox.labels.get(COMPONENT_LABEL) != "backend"
                ):
                    raise AdminFoundationError("refusing to delete a sandbox owned elsewhere")
                sandbox_id = sandbox.id
                gateway.sandbox.delete(
                    backend["name"],
                    workspace=auth["workspace"],
                    allow_missing=True,
                    timeout_seconds=900,
                )
                gateway.sandbox.wait_deleted(
                    backend["name"],
                    workspace=auth["workspace"],
                    expected_sandbox_id=sandbox_id,
                    timeout_seconds=900,
                )
                result = "deleted"
    evidence = {
        "name": backend["name"],
        "id": sandbox_id,
        "workspace": auth["workspace"],
        "result": result,
    }
    _write_json(args.artifact_dir / "backend-sandbox-deletion.json", evidence)
    ctx.report = evidence
    return evidence


if __name__ == "__main__":
    run.main()
