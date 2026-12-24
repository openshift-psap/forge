"""Create one installation-owned OpenShell workspace through the Gateway."""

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
) -> None:
    """Ensure the approved OpenShell workspace exists and is owned by this install."""
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Check the install report, explicit target, and hashed runtime inputs."""
    namespaces = report_namespaces(args.install_report)
    if "run" not in namespaces:
        raise AdminFoundationError("install report does not include the OpenShell run namespace")
    ctx.oc, ctx.installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.install_report,
        review_sha256=args.review_sha256,
        namespace=namespaces["run"],
        namespace_role="run",
        inputs={
            "gateway_client_config": args.gateway_client_config,
            "runtime_workloads": args.runtime_workloads,
        },
    )
    try:
        ctx.gateway_config = json.loads(args.gateway_client_config.read_text(encoding="utf-8"))
        ctx.workloads = json.loads(args.runtime_workloads.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AdminFoundationError("reviewed Gateway runtime inputs are invalid") from exc
    if (
        ctx.gateway_config.get("installation_id") != ctx.installation_id
        or ctx.gateway_config.get("run_namespace") != namespaces["run"]
        or ctx.gateway_config.get("gateway_namespace") != namespaces["gateway"]
    ):
        raise AdminFoundationError("reviewed Gateway client settings do not match this install")
    ctx.gateway_namespace = namespaces["gateway"]


@task
def ensure_workspace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Create or verify the workspace using the authenticated Gateway API."""
    auth = ctx.gateway_config
    with authenticated_gateway(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        gateway_namespace=ctx.gateway_namespace,
        gateway_service=auth["gateway_service"],
        gateway_service_port=auth["gateway_service_port"],
        operator_secret=auth["operator_secret"],
    ) as gateway:
        existing = {workspace.name: workspace for workspace in gateway.workspace.list_all()}
        workspace = existing.get(auth["workspace"])
        if workspace is None:
            workspace = gateway.workspace.create(
                auth["workspace"], labels={INSTALLATION_LABEL: ctx.installation_id}
            )
        elif workspace.labels.get(INSTALLATION_LABEL) != ctx.installation_id:
            raise AdminFoundationError("refusing to reuse an OpenShell workspace owned elsewhere")
    _write_json(
        args.artifact_dir / "openshell-workspace.json",
        {
            "name": auth["workspace"],
            "namespace": auth["run_namespace"],
            "installation_id": ctx.installation_id,
            "result": "ready",
        },
    )
    return f"Verified OpenShell workspace {auth['workspace']} through the Gateway"


if __name__ == "__main__":
    run.main()
