"""Install the approved Agent Sandbox controller and wait for readiness."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.approval import (
    require_approved_inputs,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _run,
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
    namespace: str,
    controller_name: str,
    manifest: str | Path,
    review_report: str | Path,
    review_sha256: str,
) -> None:
    """Apply the reviewed controller manifest and wait for the CRD and deployment."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    manifest = Path(manifest)
    review_report = Path(review_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Check the approved controller manifest and target."""
    ctx.oc, installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.review_report,
        review_sha256=args.review_sha256,
        namespace=args.namespace,
        namespace_role="controller",
        inputs={"controller_install": args.manifest},
    )
    if args.controller_name != f"{installation_id}-agent-sandbox-controller":
        raise AdminFoundationError("controller name does not match the reviewed installation")


@task
def apply_controller(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Apply the Agent Sandbox controller manifest."""
    _run(
        [*ctx.oc, "apply", "-f", str(args.manifest)],
        operation=f"Apply controller manifest for Deployment/{args.controller_name} in namespace {args.namespace}",
    )
    _write_json(
        args.artifact_dir / "controller-install.json",
        {
            "kind": "Deployment",
            "name": args.controller_name,
            "namespace": args.namespace,
            "result": "manifest_applied",
        },
    )
    return f"Applied Agent Sandbox controller {args.controller_name} in {args.namespace}"


@task
def wait_for_sandbox_crd(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Wait for Kubernetes to establish the Sandbox CRD."""
    _run(
        [
            *ctx.oc,
            "wait",
            "--for=condition=Established",
            "crd/sandboxes.agents.x-k8s.io",
            "--timeout=180s",
        ],
        timeout=240,
        operation="Wait for CustomResourceDefinition/sandboxes.agents.x-k8s.io to be established",
    )
    return "Sandbox CRD is established"


@task
def wait_for_controller(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Wait for the requested controller deployment."""
    _run(
        [
            *ctx.oc,
            "rollout",
            "status",
            f"deployment/{args.controller_name}",
            "-n",
            args.namespace,
            "--timeout=300s",
        ],
        timeout=360,
        operation=f"Wait for Deployment/{args.controller_name} in namespace {args.namespace}",
    )
    return f"Controller {args.controller_name} is ready"


if __name__ == "__main__":
    run.main()
