"""Delete the Gateway namespace created by the reviewed foundation install."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    delete_owned_resource,
    report_namespaces,
    require_approved_installation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import _write_json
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
    install_report: str | Path,
    review_sha256: str,
) -> None:
    """Delete only the reviewed OpenShell Gateway infrastructure namespace."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    install_report = Path(install_report)
    execute_tasks(locals())


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the requested namespace to the approved install report and target."""
    namespaces = report_namespaces(args.install_report)
    if args.namespace != namespaces["gateway"]:
        raise RuntimeError("Gateway namespace does not match the install report")
    ctx.oc, ctx.install = require_approved_installation(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        install_report=args.install_report,
        review_sha256=args.review_sha256,
        namespaces={"gateway": args.namespace},
    )


@task
def delete_namespace(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Delete the namespace after verifying its Forge ownership label."""
    result = delete_owned_resource(
        ctx.oc,
        kind="Namespace",
        name=args.namespace,
        namespace=None,
        installation_id=ctx.install["installation_id"],
    )
    _write_json(args.artifact_dir / "gateway-namespace.json", dict(result))
    return f"Gateway namespace {args.namespace}: {result['result']}"


if __name__ == "__main__":
    run.main()
