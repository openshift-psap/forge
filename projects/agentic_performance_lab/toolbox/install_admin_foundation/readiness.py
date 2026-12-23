"""Verify the installed foundation and persist readiness evidence."""

from __future__ import annotations

import base64
import binascii
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from projects.agentic_performance_lab.toolbox.install_admin_foundation.foundation import (
    AdminFoundationError,
    FoundationPlan,
    _read_json,
    _write_json,
)


def _validate_tls_secret(secret_data: dict[str, Any]) -> bool:
    """Check expiry, certificate chain, and certificate/private-key correspondence."""
    try:
        ca_certificate = base64.b64decode(secret_data["ca.crt"], validate=True)
        tls_certificate = base64.b64decode(secret_data["tls.crt"], validate=True)
        private_key = base64.b64decode(secret_data["tls.key"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error):
        return False

    checks = (
        (["openssl", "x509", "-noout", "-checkend", "0"], ca_certificate),
        (["openssl", "x509", "-noout", "-checkend", "0"], tls_certificate),
        (["openssl", "pkey", "-noout", "-check"], private_key),
    )
    for command, payload in checks:
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                input=payload,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode:
            return False

    try:
        certificate_public_key = subprocess.run(
            ["openssl", "x509", "-pubkey", "-noout"],
            check=False,
            capture_output=True,
            input=tls_certificate,
            timeout=30,
        )
        private_public_key = subprocess.run(
            ["openssl", "pkey", "-pubout"],
            check=False,
            capture_output=True,
            input=private_key,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if (
        certificate_public_key.returncode
        or private_public_key.returncode
        or certificate_public_key.stdout != private_public_key.stdout
    ):
        return False

    try:
        with tempfile.TemporaryDirectory(prefix="aharush-tandem-tls-") as temporary_dir:
            ca_path = Path(temporary_dir) / "ca.crt"
            certificate_path = Path(temporary_dir) / "tls.crt"
            ca_path.write_bytes(ca_certificate)
            certificate_path.write_bytes(tls_certificate)
            os.chmod(ca_path, 0o600)
            os.chmod(certificate_path, 0o600)
            verification = subprocess.run(
                ["openssl", "verify", "-CAfile", str(ca_path), str(certificate_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return verification.returncode == 0


def verify_foundation_readiness(plan: FoundationPlan) -> dict[str, Any]:
    """Check the CRD, controller, Gateway endpoint, and generated TLS certificates."""
    gateway_namespace = plan.target.namespaces["gateway"]
    controller_namespace = plan.target.namespaces["controller"]
    controller_name = f"{plan.target.installation_id}-agent-sandbox-controller"
    gateway_statefulset = f"{plan.target.installation_id}-os-openshell"
    gateway_service = gateway_statefulset
    controller = _read_json(
        plan.target.oc,
        "get",
        "deployment",
        controller_name,
        "-n",
        controller_namespace,
    )
    crd = _read_json(plan.target.oc, "get", "crd", "sandboxes.agents.x-k8s.io")
    gateway = _read_json(
        plan.target.oc, "get", "statefulset", gateway_statefulset, "-n", gateway_namespace
    )
    service = _read_json(
        plan.target.oc, "get", "endpoints", gateway_service, "-n", gateway_namespace
    )
    secret_inventory = _read_json(plan.target.oc, "get", "secrets", "-n", gateway_namespace)
    expected_tls_secrets = {"openshell-client-tls", "openshell-server-tls"}
    tls_secrets = []
    for secret in secret_inventory.get("items") or []:
        secret_name = (secret.get("metadata") or {}).get("name")
        secret_data = secret.get("data") or {}
        if secret_name not in expected_tls_secrets:
            continue
        if not _validate_tls_secret(secret_data):
            raise AdminFoundationError(
                f"OpenShell Gateway TLS Secret failed certificate validation: {secret_name}"
            )
        tls_secrets.append(secret_name)
    endpoint_addresses = [
        address.get("ip")
        for subset in service.get("subsets") or []
        for address in subset.get("addresses") or []
        if address.get("ip")
    ]
    established = any(
        condition.get("type") == "Established" and condition.get("status") == "True"
        for condition in crd.get("status", {}).get("conditions", [])
    )
    controller_ready = int(controller.get("status", {}).get("readyReplicas") or 0)
    gateway_ready = int(gateway.get("status", {}).get("readyReplicas") or 0)
    if not established or controller_ready < 1 or gateway_ready < 1:
        raise AdminFoundationError("post-install readiness check failed")
    if not endpoint_addresses:
        raise AdminFoundationError("OpenShell Gateway Service has no ready endpoints")
    if set(tls_secrets) != expected_tls_secrets:
        missing = sorted(expected_tls_secrets - set(tls_secrets))
        raise AdminFoundationError(
            "OpenShell Gateway did not generate all expected TLS certificate Secrets: "
            + ", ".join(missing)
        )

    return {
        "controller": {
            "namespace": controller_namespace,
            "deployment": controller_name,
            "ready_replicas": controller_ready,
            "crd_established": established,
        },
        "gateway": {
            "namespace": gateway_namespace,
            "statefulset": gateway_statefulset,
            "ready_replicas": gateway_ready,
            "service": gateway_service,
            "ready_endpoints": len(endpoint_addresses),
            "tls_certificate_secret_names": sorted(tls_secrets),
        },
        "infrastructure_namespaces": [controller_namespace, gateway_namespace],
        "authentication": "deferred to the next checkpoint",
        "agent_and_backend_workloads": "not deployed",
    }


def mark_foundation_ready(plan: FoundationPlan, readiness: dict[str, Any]) -> dict[str, Any]:
    """Persist and return the verified foundation readiness report."""
    report = {**plan.report, "status": "READY_ADMIN_FOUNDATION", "readiness": readiness}
    _write_json(plan.output_dir / "admin-foundation-readiness.json", report)
    return report
