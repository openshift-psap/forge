"""Read the controller, Gateway and TLS readiness on the explicit target."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _read_json,
    _write_json,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    _verify_target,
    explicit_target,
    validate_api_server,
)
from projects.agentic_performance_lab.toolbox.verify_admin_foundation.checks import (
    _validate_tls_secret,
)
from projects.core.dsl import entrypoint, execute_tasks, retry, task


@entrypoint
def run(
    *,
    kubeconfig: str | Path,
    target_context: str,
    expected_api_server: str,
    installation_id: str,
    controller_namespace: str,
    controller_name: str,
    gateway_namespace: str,
    gateway_name: str,
    client_tls_secret_name: str,
) -> dict[str, Any]:
    """Verify the installed CRD, controller, Gateway endpoint, and TLS bundles."""
    validate_api_server(expected_api_server)
    kubeconfig = Path(kubeconfig)
    return execute_tasks(locals()).report


@task
def verify_target(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Verify the explicit cluster and both infrastructure namespaces."""
    ctx.oc = explicit_target(args.kubeconfig, args.target_context, args.expected_api_server)
    _verify_target(
        oc=ctx.oc,
        expected_api_server=args.expected_api_server,
        namespaces={"controller": args.controller_namespace, "gateway": args.gateway_namespace},
        installation_id=args.installation_id,
    )


@task
def check_controller(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Verify the established Sandbox CRD and ready controller replica."""
    crd = _read_json(ctx.oc, "get", "crd", "sandboxes.agents.x-k8s.io")
    established = any(
        condition.get("type") == "Established" and condition.get("status") == "True"
        for condition in crd.get("status", {}).get("conditions", [])
    )
    controller = _read_json(
        ctx.oc, "get", "deployment", args.controller_name, "-n", args.controller_namespace
    )
    ready_replicas = int(controller.get("status", {}).get("readyReplicas") or 0)
    if not established or ready_replicas < 1:
        raise AdminFoundationError("Agent Sandbox CRD or controller is not ready")
    ctx.controller = {
        "namespace": args.controller_namespace,
        "deployment": args.controller_name,
        "ready_replicas": ready_replicas,
        "crd_established": established,
    }
    return f"Verified Agent Sandbox controller {args.controller_name}"


@retry(attempts=6, delay=2, retry_on_exceptions=True)
@task
def check_gateway(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Verify a ready Gateway replica and a ready Service endpoint."""
    gateway = _read_json(
        ctx.oc, "get", "statefulset", args.gateway_name, "-n", args.gateway_namespace, timeout=15
    )
    endpoints = _read_json(
        ctx.oc, "get", "endpoints", args.gateway_name, "-n", args.gateway_namespace, timeout=15
    )
    ready_replicas = int(gateway.get("status", {}).get("readyReplicas") or 0)
    ready_endpoints = sum(
        1
        for subset in endpoints.get("subsets") or []
        for address in subset.get("addresses") or []
        if address.get("ip")
    )
    if ready_replicas < 1 or ready_endpoints < 1:
        raise AdminFoundationError("OpenShell Gateway has no ready replica or Service endpoint")
    ctx.gateway = {
        "namespace": args.gateway_namespace,
        "statefulset": args.gateway_name,
        "ready_replicas": ready_replicas,
        "service": args.gateway_name,
        "ready_endpoints": ready_endpoints,
    }
    return f"Verified OpenShell Gateway {args.gateway_name}"


@task
def check_gateway_tls(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Verify the two named TLS bundles without writing Secret data to artifacts."""
    names = (args.client_tls_secret_name, "openshell-server-tls")
    for name in names:
        secret = _read_json(ctx.oc, "get", "secret", name, "-n", args.gateway_namespace)
        if not _validate_tls_secret(secret.get("data") or {}):
            raise AdminFoundationError(f"OpenShell Gateway TLS Secret failed validation: {name}")
    ctx.gateway["tls_certificate_secret_names"] = list(names)
    return "Verified the Gateway client and server TLS bundles"


@task
def record_readiness(args: SimpleNamespace, ctx: SimpleNamespace) -> str:
    """Write the readiness evidence for this checkpoint."""
    ctx.report = {
        "controller": ctx.controller,
        "gateway": ctx.gateway,
        "infrastructure_namespaces": [args.controller_namespace, args.gateway_namespace],
        "authentication": "deferred to the next checkpoint",
        "agent_and_backend_workloads": "not deployed",
    }
    _write_json(args.artifact_dir / "readiness.json", ctx.report)
    return "Verified the admin foundation"


if __name__ == "__main__":
    run.main()
