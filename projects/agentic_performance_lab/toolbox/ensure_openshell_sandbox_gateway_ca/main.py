"""Ensure sandbox supervisors receive only the Gateway CA they need to trust."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml
from cryptography import x509

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation.approval import (
    report_namespaces,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.approval import (
    require_approved_inputs,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _write_json,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    INSTALLATION_LABEL,
)
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc as run_oc

MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
COMPONENT_LABEL = "forge.openshift.io/component"
SANDBOX_CA_COMPONENT = "sandbox-gateway-ca"
SERVER_TLS_SECRET = "openshell-server-tls"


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
) -> dict[str, Any]:
    """Project the reviewed Gateway CA into the run namespace for sandbox supervisors."""
    kubeconfig = Path(kubeconfig)
    gateway_client_config = Path(gateway_client_config)
    runtime_workloads = Path(runtime_workloads)
    install_report = Path(install_report)
    return execute_tasks(locals()).report


@task
def verify_review(args: SimpleNamespace, ctx: SimpleNamespace) -> None:
    """Bind the source and destination Secret names to the reviewed installation."""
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
        gateway_config = json.loads(args.gateway_client_config.read_text(encoding="utf-8"))
        workloads = json.loads(args.runtime_workloads.read_text(encoding="utf-8"))
        backend = workloads["backend_sandbox"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError("reviewed sandbox Gateway CA inputs are invalid") from exc

    expected_secret = f"{ctx.installation_id}-sandbox-client-tls"
    if (
        gateway_config.get("installation_id") != ctx.installation_id
        or gateway_config.get("gateway_namespace") != namespaces["gateway"]
        or gateway_config.get("run_namespace") != namespaces["run"]
        or gateway_config.get("sandbox_client_tls_secret") != expected_secret
        or gateway_config.get("sandbox") != backend.get("name")
        or gateway_config.get("workspace") != backend.get("workspace")
    ):
        raise AdminFoundationError("sandbox Gateway CA settings do not match the install review")
    ctx.gateway_config = gateway_config


@task
def ensure_ca_secret(args: SimpleNamespace, ctx: SimpleNamespace) -> dict[str, Any]:
    """Create an installation-owned CA-only Secret in the sandbox namespace."""
    auth = ctx.gateway_config
    secret_name = auth["sandbox_client_tls_secret"]
    gateway_namespace = auth["gateway_namespace"]
    run_namespace = auth["run_namespace"]
    client_secret = _read_secret(
        ctx.oc,
        namespace=gateway_namespace,
        secret_name=secret_name,
        required=True,
    )
    server_secret = _read_secret(
        ctx.oc,
        namespace=gateway_namespace,
        secret_name=SERVER_TLS_SECRET,
        required=True,
    )
    if client_secret is None or server_secret is None:
        raise AdminFoundationError("required Gateway TLS Secret is missing")
    ca_data = _validated_ca(client_secret, namespace=gateway_namespace, secret_name=secret_name)
    server_ca_data = _validated_ca(
        server_secret,
        namespace=gateway_namespace,
        secret_name=SERVER_TLS_SECRET,
    )
    if ca_data != server_ca_data:
        raise AdminFoundationError("OpenShell client and server Secrets trust different Gateway CAs")

    desired = _ca_only_secret(
        namespace=run_namespace,
        secret_name=secret_name,
        installation_id=ctx.installation_id,
        ca_data=ca_data,
    )
    existing = _read_secret(
        ctx.oc,
        namespace=run_namespace,
        secret_name=secret_name,
        required=False,
    )
    changed = _apply_ca_secret_if_needed(
        ctx.oc,
        existing=existing,
        desired=desired,
        installation_id=ctx.installation_id,
        namespace=run_namespace,
        secret_name=secret_name,
    )
    report = {
        "status": "SANDBOX_GATEWAY_CA_READY",
        "installation_id": ctx.installation_id,
        "gateway_namespace": gateway_namespace,
        "source_secret": secret_name,
        "run_namespace": run_namespace,
        "secret": secret_name,
        "projected_keys": ["ca.crt"],
        "private_key_projected": False,
        "secret_changed": changed,
    }
    ctx.report = report
    _write_json(args.artifact_dir / "sandbox-gateway-ca.json", report)
    return report


def _read_secret(
    oc: list[str], *, namespace: str, secret_name: str, required: bool
) -> dict[str, Any] | None:
    result = run_oc(
        *oc[1:],
        "get",
        "secret",
        secret_name,
        "--namespace",
        namespace,
        "--output",
        "json",
        "--ignore-not-found",
        check=False,
        log_stdout=False,
        log_stderr=False,
        handled_secretly=True,
    )
    if not result.success:
        raise AdminFoundationError("could not inspect a sandbox Gateway CA Secret")
    if not result.stdout.strip():
        if required:
            raise AdminFoundationError(
                f"required Gateway TLS Secret is missing: {secret_name} in {namespace}"
            )
        return None
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AdminFoundationError("target returned invalid Gateway Secret JSON") from exc
    if not isinstance(document, dict):
        raise AdminFoundationError("target returned an unexpected Gateway Secret value")
    metadata = document.get("metadata") or {}
    if metadata.get("name") != secret_name or metadata.get("namespace") != namespace:
        raise AdminFoundationError("Gateway TLS Secret identity does not match its reviewed name")
    return document


def _validated_ca(secret: dict[str, Any], *, namespace: str, secret_name: str) -> bytes:
    data = secret.get("data") or {}
    encoded_ca = data.get("ca.crt")
    if not isinstance(encoded_ca, str):
        raise AdminFoundationError(
            f"Gateway TLS Secret has no CA certificate: {secret_name} in {namespace}"
        )
    try:
        certificate_bytes = base64.b64decode(encoded_ca, validate=True)
        certificate = x509.load_pem_x509_certificate(certificate_bytes)
        constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
    except Exception as exc:
        raise AdminFoundationError("Gateway TLS Secret has invalid CA certificate data") from exc
    now = datetime.now(UTC)
    if (
        not constraints.ca
        or certificate.not_valid_before_utc > now
        or certificate.not_valid_after_utc <= now
    ):
        raise AdminFoundationError("Gateway TLS Secret CA certificate is not currently valid")
    return certificate_bytes


def _ca_only_secret(
    *, namespace: str, secret_name: str, installation_id: str, ca_data: bytes
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {
                INSTALLATION_LABEL: installation_id,
                MANAGED_BY_LABEL: "forge",
                COMPONENT_LABEL: SANDBOX_CA_COMPONENT,
            },
        },
        "type": "Opaque",
        "data": {"ca.crt": base64.b64encode(ca_data).decode("ascii")},
    }


def _apply_ca_secret_if_needed(
    oc: list[str],
    *,
    existing: dict[str, Any] | None,
    desired: dict[str, Any],
    installation_id: str,
    namespace: str,
    secret_name: str,
) -> bool:
    if existing is not None:
        metadata = existing.get("metadata") or {}
        labels = metadata.get("labels") or {}
        if (
            metadata.get("name") != secret_name
            or metadata.get("namespace") != namespace
            or labels.get(INSTALLATION_LABEL) != installation_id
            or labels.get(MANAGED_BY_LABEL) != "forge"
            or labels.get(COMPONENT_LABEL) != SANDBOX_CA_COMPONENT
            or existing.get("type") != "Opaque"
        ):
            raise AdminFoundationError("refusing to replace an unowned sandbox Gateway CA Secret")
        data = existing.get("data") or {}
        if not isinstance(data, dict) or set(data) != {"ca.crt"}:
            raise AdminFoundationError("sandbox Gateway CA Secret must contain only ca.crt")
        if data == desired["data"]:
            return False

    applied = run_oc(
        *oc[1:],
        "apply",
        "--filename",
        "-",
        input_text=yaml.safe_dump(desired, sort_keys=True),
        check=False,
        log_stdout=False,
        log_stderr=False,
        handled_secretly=True,
    )
    if not applied.success:
        raise AdminFoundationError("could not apply the sandbox Gateway CA Secret")
    return True


if __name__ == "__main__":
    run.main()
