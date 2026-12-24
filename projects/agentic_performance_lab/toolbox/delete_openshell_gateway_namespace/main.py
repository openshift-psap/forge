"""Delete the Gateway namespace created by the reviewed foundation install."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    can_delete,
    read_optional_resource,
    report_namespaces,
    require_approved_installation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import _run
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
    namespace = read_optional_resource(ctx.oc, kind="namespace", name=args.namespace)
    if namespace is None:
        return f"Gateway namespace {args.namespace} is already absent"
    labels = namespace.get("metadata", {}).get("labels") or {}
    installation_id = ctx.install["installation_id"]
    if labels.get("forge.openshift.io/installation") != installation_id:
        raise RuntimeError(f"refusing to delete unowned namespace {args.namespace}")

    can_delete(ctx.oc, kind="Namespace")
    _run(
        [
            *ctx.oc,
            "delete",
            "namespace",
            args.namespace,
            "--ignore-not-found=true",
            "--wait=true",
            "--timeout=180s",
        ],
        timeout=240,
    )
    if read_optional_resource(ctx.oc, kind="namespace", name=args.namespace) is not None:
        raise RuntimeError(f"Gateway namespace still exists after deletion: {args.namespace}")
    return f"Deleted Gateway namespace {args.namespace}"


if __name__ == "__main__":
    run.main()
