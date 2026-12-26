"""Tests for projecting only the Gateway CA to sandbox supervisors."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from projects.agentic_performance_lab.toolbox.ensure_openshell_sandbox_gateway_ca import (
    main as sandbox_gateway_ca,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    INSTALLATION_LABEL,
)

INSTALLATION_ID = "aharush-tandem-lab01"
GATEWAY_NAMESPACE = f"{INSTALLATION_ID}-os"
RUN_NAMESPACE = f"{INSTALLATION_ID}-run"
CLIENT_TLS_SECRET = f"{INSTALLATION_ID}-sandbox-client-tls"


def _ca_certificate(common_name: str) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def _source_secret(namespace: str, name: str, ca_data: bytes) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "kubernetes.io/tls",
        "data": {
            "ca.crt": base64.b64encode(ca_data).decode("ascii"),
            "tls.crt": "CLIENT_CERTIFICATE_MUST_NOT_BE_COPIED",
            "tls.key": "CLIENT_PRIVATE_KEY_MUST_NOT_BE_COPIED",
        },
    }


def _context(
    tmp_path: Path, ca_data: bytes
) -> tuple[SimpleNamespace, SimpleNamespace, dict[str, Any]]:
    source = {
        (GATEWAY_NAMESPACE, CLIENT_TLS_SECRET): _source_secret(
            GATEWAY_NAMESPACE, CLIENT_TLS_SECRET, ca_data
        ),
        (GATEWAY_NAMESPACE, "openshell-server-tls"): _source_secret(
            GATEWAY_NAMESPACE, "openshell-server-tls", ca_data
        ),
    }
    stored: dict[tuple[str, str], dict] = {}
    commands: list[tuple[tuple, dict]] = []

    def run(*arguments, **kwargs):
        commands.append((arguments, kwargs))
        action_index = next(
            (index for index, value in enumerate(arguments) if value in {"get", "apply"}),
            None,
        )
        assert action_index is not None
        if arguments[action_index] == "get":
            secret_name = arguments[action_index + 2]
            namespace = arguments[arguments.index("--namespace") + 1]
            secret = stored.get((namespace, secret_name), source.get((namespace, secret_name)))
            return SimpleNamespace(
                success=True,
                stdout=json.dumps(secret) if secret is not None else "",
            )
        secret = yaml.safe_load(kwargs["input_text"])
        stored[(secret["metadata"]["namespace"], secret["metadata"]["name"])] = secret
        return SimpleNamespace(success=True, stdout="")

    args = SimpleNamespace(artifact_dir=tmp_path)
    ctx = SimpleNamespace(
        oc=["oc", "--kubeconfig", "/explicit/target.kubeconfig", "--context", "test-target"],
        installation_id=INSTALLATION_ID,
        gateway_config={
            "installation_id": INSTALLATION_ID,
            "gateway_namespace": GATEWAY_NAMESPACE,
            "run_namespace": RUN_NAMESPACE,
            "sandbox_client_tls_secret": CLIENT_TLS_SECRET,
            "sandbox": "aharush-tandem-6266",
            "workspace": "aharush-tandem-2fc8",
        },
    )
    return args, ctx, {"run": run, "stored": stored, "commands": commands}


def test_projects_only_the_gateway_ca_and_writes_secret_free_evidence(
    tmp_path: Path,
) -> None:
    ca_data = _ca_certificate("gateway-test-ca")
    args, ctx, state = _context(tmp_path, ca_data)

    with patch.object(sandbox_gateway_ca, "run_oc", side_effect=state["run"]):
        result = sandbox_gateway_ca.ensure_ca_secret.original_func(args, ctx)

    secret = state["stored"][(RUN_NAMESPACE, CLIENT_TLS_SECRET)]
    assert secret["type"] == "Opaque"
    assert secret["metadata"]["labels"][INSTALLATION_LABEL] == INSTALLATION_ID
    assert secret["data"] == {"ca.crt": base64.b64encode(ca_data).decode("ascii")}
    assert result["status"] == "SANDBOX_GATEWAY_CA_READY"
    assert result["projected_keys"] == ["ca.crt"]
    assert result["private_key_projected"] is False
    assert "tls.key" not in json.dumps(result)
    assert "tls.crt" not in json.dumps(result)
    apply_call = next(kwargs for arguments, kwargs in state["commands"] if "apply" in arguments)
    assert apply_call["handled_secretly"] is True
    assert apply_call["log_stdout"] is False
    assert "CLIENT_PRIVATE_KEY_MUST_NOT_BE_COPIED" not in apply_call["input_text"]
    assert "CLIENT_CERTIFICATE_MUST_NOT_BE_COPIED" not in apply_call["input_text"]
    evidence = json.loads((tmp_path / "sandbox-gateway-ca.json").read_text(encoding="utf-8"))
    assert evidence == result
    serialized_evidence = json.dumps(evidence)
    assert base64.b64encode(ca_data).decode("ascii") not in serialized_evidence
    assert "-----BEGIN CERTIFICATE-----" not in serialized_evidence


def test_reuses_an_owned_ca_secret_without_writing_again(tmp_path: Path) -> None:
    ca_data = _ca_certificate("gateway-test-ca")
    args, ctx, state = _context(tmp_path, ca_data)
    desired = sandbox_gateway_ca._ca_only_secret(
        namespace=RUN_NAMESPACE,
        secret_name=CLIENT_TLS_SECRET,
        installation_id=INSTALLATION_ID,
        ca_data=ca_data,
    )
    state["stored"][(RUN_NAMESPACE, CLIENT_TLS_SECRET)] = desired

    with patch.object(sandbox_gateway_ca, "run_oc", side_effect=state["run"]):
        result = sandbox_gateway_ca.ensure_ca_secret.original_func(args, ctx)

    assert result["secret_changed"] is False
    assert all("apply" not in arguments for arguments, _ in state["commands"])


def test_refuses_to_replace_a_secret_owned_by_another_installation(tmp_path: Path) -> None:
    ca_data = _ca_certificate("gateway-test-ca")
    args, ctx, state = _context(tmp_path, ca_data)
    existing = sandbox_gateway_ca._ca_only_secret(
        namespace=RUN_NAMESPACE,
        secret_name=CLIENT_TLS_SECRET,
        installation_id=INSTALLATION_ID,
        ca_data=ca_data,
    )
    existing["metadata"]["labels"][INSTALLATION_LABEL] = "aharush-tandem-lab02"
    state["stored"][(RUN_NAMESPACE, CLIENT_TLS_SECRET)] = existing

    with (
        patch.object(sandbox_gateway_ca, "run_oc", side_effect=state["run"]),
        pytest.raises(AdminFoundationError, match="unowned sandbox Gateway CA Secret"),
    ):
        sandbox_gateway_ca.ensure_ca_secret.original_func(args, ctx)

    assert all("apply" not in arguments for arguments, _ in state["commands"])


def test_rejects_a_gateway_client_ca_that_does_not_match_the_server_ca(
    tmp_path: Path,
) -> None:
    args, ctx, state = _context(tmp_path, _ca_certificate("client-ca"))
    server_secret = _source_secret(
        GATEWAY_NAMESPACE,
        "openshell-server-tls",
        _ca_certificate("different-server-ca"),
    )
    # Replace the server Secret returned by the mocked target.
    original_run = state["run"]

    def run(*arguments, **kwargs):
        action_index = next(
            (index for index, value in enumerate(arguments) if value in {"get", "apply"}),
            None,
        )
        if action_index is not None and arguments[action_index : action_index + 2] == (
            "get",
            "secret",
        ):
            secret_name = arguments[action_index + 2]
            namespace = arguments[arguments.index("--namespace") + 1]
            if namespace == GATEWAY_NAMESPACE and secret_name == "openshell-server-tls":
                return SimpleNamespace(success=True, stdout=json.dumps(server_secret))
        return original_run(*arguments, **kwargs)

    with (
        patch.object(sandbox_gateway_ca, "run_oc", side_effect=run),
        pytest.raises(AdminFoundationError, match="trust different Gateway CAs"),
    ):
        sandbox_gateway_ca.ensure_ca_secret.original_func(args, ctx)

    assert not (tmp_path / "sandbox-gateway-ca.json").exists()
