"""Create the approved namespace for the OpenShell Gateway."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.approval import (
    require_approved_inputs,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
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
    manifest: str | Path,
    review_report: str | Path,
    review_sha256: str,
) -> None:
    """Apply the reviewed OpenShell Gateway namespace manifest."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    manifest = Path(manifest)
    review_report = Path(review_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Check the approved namespace manifest and target."""
    ctx.oc, _ = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.review_report,
        review_sha256=args.review_sha256,
        namespace=args.namespace,
        namespace_role="gateway",
        inputs={"foundation_namespaces": args.manifest},
    )


@task
def create_namespace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Apply the OpenShell Gateway namespace manifest."""
    _run(
        [*ctx.oc, "apply", "-f", str(args.manifest)],
        operation=f"Apply Namespace/{args.namespace}",
    )
    _write_json(
        args.artifact_dir / "gateway-namespace.json",
        {"kind": "Namespace", "name": args.namespace, "namespace": None, "result": "applied"},
    )
    return f"Created or verified namespace {args.namespace}"


if __name__ == "__main__":
    run.main()
