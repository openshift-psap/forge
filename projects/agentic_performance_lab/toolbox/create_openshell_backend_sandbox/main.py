"""Create and wait for one reviewed backend Sandbox in its OpenShell workspace."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from google.protobuf.struct_pb2 import Struct
from openshell._proto import openshell_pb2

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
) -> None:
    """Create the approved backend sandbox and wait for OpenShell readiness."""
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Validate the reviewed sandbox image, resources, workspace and target."""
    namespaces = report_namespaces(args.install_report)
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
        workloads = json.loads(args.runtime_workloads.read_text(encoding="utf-8"))
        ctx.backend = workloads["backend_sandbox"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError("reviewed backend sandbox settings are invalid") from exc
    if (
        ctx.gateway_config.get("installation_id") != ctx.installation_id
        or ctx.backend.get("name") != ctx.gateway_config.get("sandbox")
        or ctx.backend.get("workspace") != ctx.gateway_config.get("workspace")
    ):
        raise AdminFoundationError("reviewed sandbox and workspace names do not match")


@task
def create_or_reuse_backend(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Create a digest-pinned backend sandbox or reuse only its owned instance."""
    auth = ctx.gateway_config
    backend = ctx.backend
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
        if workspace is None or workspace.labels.get(INSTALLATION_LABEL) != ctx.installation_id:
            raise AdminFoundationError("owned OpenShell workspace is missing")
        sandboxes = gateway.sandbox.list_all(workspace=auth["workspace"])
        if any(item.name != backend["name"] for item in sandboxes):
            raise AdminFoundationError("OpenShell workspace contains an unexpected sandbox")
        sandbox = next((item for item in sandboxes if item.name == backend["name"]), None)
        if sandbox is not None:
            if (
                sandbox.labels.get(INSTALLATION_LABEL) != ctx.installation_id
                or sandbox.labels.get(COMPONENT_LABEL) != "backend"
            ):
                raise AdminFoundationError("refusing to reuse an OpenShell sandbox owned elsewhere")
        else:
            resources = Struct()
            resources.update({"limits": backend["resources"]})
            spec = openshell_pb2.SandboxSpec(
                template=openshell_pb2.SandboxTemplate(image=backend["image"], resources=resources),
                command=["sleep", "infinity"],
            )
            sandbox = gateway.sandbox.create(
                workspace=auth["workspace"],
                name=backend["name"],
                spec=spec,
                labels={
                    INSTALLATION_LABEL: ctx.installation_id,
                    COMPONENT_LABEL: "backend",
                },
            )
        ready = gateway.sandbox.wait_ready(
            backend["name"], workspace=auth["workspace"], timeout_seconds=900
        )
    ctx.sandbox_id = ready.id
    _write_json(
        args.artifact_dir / "backend-sandbox.json",
        {
            "name": backend["name"],
            "id": ready.id,
            "workspace": auth["workspace"],
            "namespace": auth["run_namespace"],
            "image": backend["image"],
            "phase": "READY",
            "installation_id": ctx.installation_id,
        },
    )
    return f"Backend sandbox {backend['name']} is ready in {auth['workspace']}"


if __name__ == "__main__":
    run.main()
