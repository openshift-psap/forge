"""Verify Forge's test-only mTLS operator identity can call the Gateway API."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    report_namespaces,
)
from projects.agentic_performance_lab.toolbox.openshell_gateway_client import (
    authenticated_gateway,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.approval import (
    require_approved_inputs,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _write_json,
)
from projects.core.dsl import entrypoint, execute_tasks, task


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
) -> dict[str, str | int]:
    """Prove authenticated access before installing workspace resources."""
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the Gateway call to the reviewed install plan and explicit target."""
    namespaces = report_namespaces(args.install_report)
    ctx.oc, ctx.installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.install_report,
        review_sha256=args.review_sha256,
        namespace=namespaces["gateway"],
        namespace_role="gateway",
        inputs={
            "gateway_client_config": args.gateway_client_config,
            "runtime_workloads": args.runtime_workloads,
        },
    )
    try:
        ctx.gateway_config = json.loads(args.gateway_client_config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdminFoundationError("reviewed Gateway client settings are invalid") from exc


@task
def verify_authenticated_access(
    args: SimpleNamespace, ctx: SimpleNamespace
) -> dict[str, str | int]:
    """Call the protected Workspace API through the loopback Gateway forward."""
    auth = ctx.gateway_config
    with authenticated_gateway(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        gateway_namespace=auth["gateway_namespace"],
        gateway_service=auth["gateway_service"],
        gateway_service_port=auth["gateway_service_port"],
        operator_secret=auth["operator_secret"],
    ) as gateway:
        workspaces = gateway.workspace.list_all()
    ctx.report = {
        "status": "AUTHENTICATED",
        "auth_mode": auth["auth_mode"],
        "gateway_service": auth["gateway_service"],
        "identity": "Forge test-only mTLS operator certificate",
        "existing_workspace_count": len(workspaces),
    }
    _write_json(args.artifact_dir / "gateway-authentication.json", ctx.report)
    return ctx.report


if __name__ == "__main__":
    run.main()
