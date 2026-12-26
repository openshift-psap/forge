"""Run a safe write/read/remove check inside the real backend sandbox."""

from __future__ import annotations

import json
import shlex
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
    """Verify the exact backend Sandbox and prove its workspace mount is usable."""
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Validate the reviewed target and sandbox identifiers."""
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
        ctx.backend = json.loads(args.runtime_workloads.read_text(encoding="utf-8"))[
            "backend_sandbox"
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError("reviewed backend sandbox settings are invalid") from exc


@task
def verify_ready_and_storage(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Verify readiness, workspace PVC mount, and actual write/read/remove operations."""
    auth = ctx.gateway_config
    backend = ctx.backend
    marker_path = f"/sandbox/.forge-readiness-{ctx.installation_id}"
    marker = f"forge-ready-{ctx.installation_id}"
    command = (
        "set -eu; "
        "awk '$2 == \"/sandbox\" { found=1 } END { exit !found }' /proc/mounts; "
        f"printf '%s' {shlex.quote(marker)} > {shlex.quote(marker_path)}; "
        f'test "$(cat {shlex.quote(marker_path)})" = {shlex.quote(marker)}; '
        f"rm -f {shlex.quote(marker_path)}"
    )
    with authenticated_gateway(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        gateway_namespace=auth["gateway_namespace"],
        gateway_service=auth["gateway_service"],
        gateway_service_port=auth["gateway_service_port"],
        operator_secret=auth["operator_secret"],
    ) as gateway:
        sandbox = next(
            (
                item
                for item in gateway.sandbox.list_all(workspace=auth["workspace"])
                if item.name == backend["name"]
            ),
            None,
        )
        if (
            sandbox is None
            or sandbox.labels.get(INSTALLATION_LABEL) != ctx.installation_id
            or sandbox.labels.get(COMPONENT_LABEL) != "backend"
        ):
            raise AdminFoundationError("reviewed backend sandbox is missing or not Forge-owned")
        ready = gateway.sandbox.wait_ready(
            backend["name"], workspace=auth["workspace"], timeout_seconds=120
        )
        result = gateway.sandbox.exec(
            backend["name"],
            ["/bin/sh", "-c", command],
            workspace=auth["workspace"],
            timeout_seconds=60,
        )
        if result.exit_code != 0:
            raise AdminFoundationError(
                "backend sandbox failed its workspace mount write/read/remove check"
            )
    report = {
        "status": "READY_BACKEND_SANDBOX",
        "workspace": auth["workspace"],
        "sandbox": backend["name"],
        "sandbox_id": ready.id,
        "namespace": auth["run_namespace"],
        "image": backend["image"],
        "ready": True,
        "workspace_mount_write_read_remove": "passed",
    }
    _write_json(args.artifact_dir / "backend-sandbox-readiness.json", report)
    ctx.readiness = report
    return f"Verified ready sandbox {backend['name']} and its persistent workspace mount"


@task
def record_readiness(args: SimpleNamespace, ctx: SimpleNamespace) -> dict[str, str]:
    """Return the secret-free backend Sandbox readiness evidence."""
    ctx.report = ctx.readiness
    return ctx.readiness


if __name__ == "__main__":
    run.main()
