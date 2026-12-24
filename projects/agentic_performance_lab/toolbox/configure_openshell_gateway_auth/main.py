"""Enable test-only OpenShell operator access with a Forge-managed mTLS identity."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.configure_openshell_gateway_auth.certificates import (
    ensure_operator_secret,
)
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
    release: str,
    chart: str | Path,
    values: str | Path,
    post_renderer: str | Path,
    review_report: str | Path,
    review_sha256: str,
) -> dict[str, str | bool]:
    """Create the temporary operator Secret and upgrade the reviewed Gateway to mTLS."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    chart = Path(chart)
    values = Path(values)
    post_renderer = Path(post_renderer)
    review_report = Path(review_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the operator identity and Gateway upgrade to the approved target and chart."""
    ctx.oc, ctx.installation_id = require_approved_inputs(
        kubeconfig=args.kubeconfig,
        target_context=args.target_context,
        expected_api_server=args.expected_api_server,
        review_report=args.review_report,
        review_sha256=args.review_sha256,
        namespace=args.namespace,
        namespace_role="gateway",
        inputs={
            "patched_gateway_chart": args.chart,
            "gateway_operator_values": args.values,
            "gateway_post_renderer": args.post_renderer,
        },
    )
    if args.release != f"{ctx.installation_id}-os":
        raise AdminFoundationError("Gateway release does not match the reviewed installation")
    ctx.operator_secret = f"{ctx.installation_id}-gateway-operator-tls"
    ctx.client_ca_secret = f"{ctx.installation_id}-gateway-client-ca"


@task
def ensure_operator_identity(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Create or reuse a bounded test operator identity in the dedicated Gateway namespace."""
    ctx.operator_valid_until, ctx.secret_changed = ensure_operator_secret(
        oc=ctx.oc,
        namespace=args.namespace,
        secret_name=ctx.operator_secret,
        client_ca_secret_name=ctx.client_ca_secret,
        installation_id=ctx.installation_id,
    )
    return "Forge test Gateway operator identity is ready"


@task
def enable_gateway_mtls(args: SimpleNamespace, ctx: SimpleNamespace) -> dict[str, str | bool]:
    """Apply the reviewed Gateway mTLS settings and wait for the Gateway rollout."""
    _run(
        [
            "helm",
            "--kubeconfig",
            str(args.kubeconfig),
            "--kube-context",
            args.target_context,
            "upgrade",
            "--install",
            args.release,
            str(args.chart),
            "--namespace",
            args.namespace,
            "--values",
            str(args.values),
            "--post-renderer",
            str(args.post_renderer),
            "--wait",
            "--timeout",
            "10m",
        ],
        timeout=720,
        operation=f"Enable mTLS for Gateway release {args.release}",
    )
    statefulset = f"{args.release}-openshell"
    if ctx.secret_changed:
        _run(
            [
                *ctx.oc,
                "rollout",
                "restart",
                f"statefulset/{statefulset}",
                "--namespace",
                args.namespace,
            ],
            operation=f"Reload Gateway mTLS Secret in StatefulSet/{statefulset}",
        )
    _run(
        [
            *ctx.oc,
            "rollout",
            "status",
            f"statefulset/{statefulset}",
            "--namespace",
            args.namespace,
            "--timeout=600s",
        ],
        timeout=660,
        operation=f"Wait for StatefulSet/{statefulset} after mTLS configuration",
    )
    report = {
        "status": "MTLS_OPERATOR_READY",
        "auth_mode": "mtls-operator",
        "gateway_release": args.release,
        "operator_secret": ctx.operator_secret,
        "client_ca_secret": ctx.client_ca_secret,
        "operator_certificate_valid_until": ctx.operator_valid_until.astimezone(UTC).isoformat(),
        "operator_secret_updated": ctx.secret_changed,
    }
    ctx.report = report
    _write_json(args.artifact_dir / "gateway-operator-auth.json", report)
    return report


if __name__ == "__main__":
    run.main()
