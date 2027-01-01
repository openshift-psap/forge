"""Build an authenticated OpenShell SDK client for one explicit cluster target."""

from __future__ import annotations

import base64
import selectors
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from openshell import SandboxClient, TlsConfig, WorkspaceClient

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _oc_prefix,
)
from projects.core.dsl.utils.k8s import oc as run_oc


@dataclass
class AuthenticatedGateway:
    sandbox: SandboxClient
    workspace: WorkspaceClient


@contextmanager
def _gateway_port_forward(
    *,
    kubeconfig: Path,
    target_context: str,
    gateway_namespace: str,
    gateway_service: str,
    gateway_service_port: int,
) -> Iterator[str]:
    """Forward the private Gateway Service to an ephemeral loopback-only port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as port_reservation:
        port_reservation.bind(("127.0.0.1", 0))
        local_port = port_reservation.getsockname()[1]

    command = [
        *_oc_prefix(kubeconfig, target_context),
        "port-forward",
        "--namespace",
        gateway_namespace,
        "--address",
        "127.0.0.1",
        f"service/{gateway_service}",
        f"{local_port}:{gateway_service_port}",
    ]
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError:
        raise AdminFoundationError("could not start the OpenShell Gateway port-forward") from None

    selector = selectors.DefaultSelector()
    try:
        if process.stdout is None:
            raise AdminFoundationError("OpenShell Gateway port-forward has no status stream")
        selector.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 30
        ready = False
        while not ready:
            if process.poll() is not None:
                raise AdminFoundationError(
                    f"OpenShell Gateway port-forward exited with status {process.returncode}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AdminFoundationError("OpenShell Gateway port-forward did not become ready")
            for key, _ in selector.select(timeout=remaining):
                line = key.fileobj.readline()
                ready = f"Forwarding from 127.0.0.1:{local_port} -> {gateway_service_port}" in line
                if ready:
                    break
        yield f"127.0.0.1:{local_port}"
    finally:
        selector.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.stdout is not None:
            process.stdout.close()


@contextmanager
def authenticated_gateway(
    *,
    kubeconfig: Path,
    target_context: str,
    gateway_namespace: str,
    gateway_service: str,
    gateway_service_port: int,
    operator_secret: str,
) -> Iterator[AuthenticatedGateway]:
    """Open an operator mTLS client using Forge-managed test credentials."""
    if (
        not gateway_service.startswith("aharush-tandem-")
        or not operator_secret.startswith("aharush-tandem-")
        or type(gateway_service_port) is not int
        or not 1 <= gateway_service_port <= 65535
    ):
        raise AdminFoundationError("OpenShell Gateway Service target is invalid")

    oc = _oc_prefix(kubeconfig, target_context)
    try:
        ca_bytes = _read_secret_value(
            oc,
            namespace=gateway_namespace,
            secret="openshell-server-tls",
            key="ca.crt",
            description="Gateway trust certificate",
        )
        certificate_bytes = _read_secret_value(
            oc,
            namespace=gateway_namespace,
            secret=operator_secret,
            key="tls.crt",
            description="Forge Gateway operator certificate",
        )
        key_bytes = _read_secret_value(
            oc,
            namespace=gateway_namespace,
            secret=operator_secret,
            key="tls.key",
            description="Forge Gateway operator private key",
        )
    except AdminFoundationError as exc:
        raise AdminFoundationError(
            "could not read Gateway mTLS credentials from the target"
        ) from exc
    if b"-----BEGIN CERTIFICATE-----" not in ca_bytes:
        raise AdminFoundationError("Gateway CA Secret does not contain a PEM certificate")

    with tempfile.TemporaryDirectory(prefix="aharush-tandem-openshell-mtls-") as directory:
        ca_path = Path(directory) / "gateway-ca.crt"
        certificate_path = Path(directory) / "operator.crt"
        key_path = Path(directory) / "operator.key"
        for path, contents in (
            (ca_path, ca_bytes),
            (certificate_path, certificate_bytes),
            (key_path, key_bytes),
        ):
            path.write_bytes(contents)
            path.chmod(0o600)
        with _gateway_port_forward(
            kubeconfig=kubeconfig,
            target_context=target_context,
            gateway_namespace=gateway_namespace,
            gateway_service=gateway_service,
            gateway_service_port=gateway_service_port,
        ) as client_endpoint:
            client = SandboxClient(
                client_endpoint,
                tls=TlsConfig(ca_path=ca_path, cert_path=certificate_path, key_path=key_path),
            )
            try:
                client.health()
                yield AuthenticatedGateway(
                    sandbox=client,
                    workspace=WorkspaceClient.from_sandbox_client(client),
                )
            finally:
                client.close()


def _read_secret_value(
    oc: list[str], *, namespace: str, secret: str, key: str, description: str
) -> bytes:
    """Read one Secret field without logging its contents or exposing other fields."""
    json_path = key.replace(".", r"\.")
    result = run_oc(
        *oc[1:],
        "get",
        "secret",
        secret,
        "--namespace",
        namespace,
        f"--output=jsonpath={{.data.{json_path}}}",
        check=False,
        log_stdout=False,
        log_stderr=False,
        handled_secretly=True,
    )
    if not result.success:
        raise AdminFoundationError(f"could not read the {description}")
    try:
        return base64.b64decode(result.stdout, validate=True)
    except ValueError as exc:
        raise AdminFoundationError(f"target returned invalid data for the {description}") from exc
