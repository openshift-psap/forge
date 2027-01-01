"""Tests for Forge-managed, test-only OpenShell operator mTLS credentials."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from projects.agentic_performance_lab.toolbox.configure_openshell_gateway_auth import (
    certificates,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    INSTALLATION_LABEL,
)


def _server_ca() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gateway-test-server-ca")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def test_operator_secret_is_test_scoped_and_reused_without_printing_key() -> None:
    gateway_server_ca = _server_ca()
    stored_secrets: dict[str, dict] = {}
    commands: list[tuple[list[str], dict]] = []

    def run(*arguments, **kwargs):
        commands.append((list(arguments), kwargs))
        command_index = next(
            (index for index, value in enumerate(arguments) if value in {"get", "apply"}),
            None,
        )
        if command_index is not None and arguments[command_index : command_index + 2] == (
            "get",
            "secret",
        ):
            secret_name = arguments[command_index + 2]
            if secret_name == "openshell-server-tls":
                output = base64.b64encode(gateway_server_ca).decode("ascii")
            else:
                secret = stored_secrets.get(secret_name)
                output = json.dumps(secret) if secret is not None else ""
            return SimpleNamespace(success=True, stdout=output)
        if command_index is not None and arguments[command_index] == "apply":
            for secret in yaml.safe_load_all(kwargs["input_text"]):
                if secret is not None:
                    stored_secrets[secret["metadata"]["name"]] = secret
            return SimpleNamespace(success=True, stdout="")
        raise AssertionError(f"unexpected target command: {list(arguments)}")

    oc = ["oc", "--kubeconfig", "/explicit/kubeconfig", "--context", "test-target"]
    with patch.object(certificates, "run_oc", side_effect=run):
        valid_until, changed = certificates.ensure_operator_secret(
            oc=oc,
            namespace="aharush-tandem-lab01-os",
            secret_name="aharush-tandem-lab01-gateway-operator-tls",
            client_ca_secret_name="aharush-tandem-lab01-gateway-client-ca",
            installation_id="aharush-tandem-lab01",
        )
        assert changed is True
        assert valid_until > datetime.now(UTC)
        operator_secret = stored_secrets["aharush-tandem-lab01-gateway-operator-tls"]
        client_ca_secret = stored_secrets["aharush-tandem-lab01-gateway-client-ca"]

        ca_bytes = base64.b64decode(operator_secret["data"]["forge-ca.crt"])
        operator_bytes = base64.b64decode(operator_secret["data"]["tls.crt"])
        key_bytes = base64.b64decode(operator_secret["data"]["tls.key"])
        trust_bundle = base64.b64decode(client_ca_secret["data"]["ca.crt"])
        ca_certificate = x509.load_pem_x509_certificate(ca_bytes)
        operator_certificate = x509.load_pem_x509_certificate(operator_bytes)
        operator_key = serialization.load_pem_private_key(key_bytes, password=None)
        organizational_units = operator_certificate.subject.get_attributes_for_oid(
            NameOID.ORGANIZATIONAL_UNIT_NAME
        )
        usage = operator_certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value

        assert any(attribute.value == "operator" for attribute in organizational_units)
        assert ExtendedKeyUsageOID.CLIENT_AUTH in usage
        assert operator_certificate.issuer == ca_certificate.subject
        assert (
            operator_key.public_key().public_numbers()
            == operator_certificate.public_key().public_numbers()
        )
        assert gateway_server_ca.strip() in trust_bundle
        assert operator_secret["metadata"]["labels"][INSTALLATION_LABEL] == "aharush-tandem-lab01"
        assert client_ca_secret["data"].keys() == {"ca.crt"}
        assert "tls.key" not in client_ca_secret["data"]
        assert all("--kubeconfig" in command and "--context" in command for command, _ in commands)
        assert all(key_bytes.decode("utf-8") not in " ".join(command) for command, _ in commands)
        applied_call = next(kwargs for command, kwargs in commands if "apply" in command)
        assert applied_call["handled_secretly"] is True
        assert applied_call["input_text"]

        reused_until, changed_again = certificates.ensure_operator_secret(
            oc=oc,
            namespace="aharush-tandem-lab01-os",
            secret_name="aharush-tandem-lab01-gateway-operator-tls",
            client_ca_secret_name="aharush-tandem-lab01-gateway-client-ca",
            installation_id="aharush-tandem-lab01",
        )

    assert changed_again is False
    assert reused_until == valid_until
    assert sum("apply" in command for command, _ in commands) == 1


def test_operator_secret_rejects_a_different_installation_owner() -> None:
    secret, _ = certificates._new_operator_secret(
        namespace="aharush-tandem-lab01-os",
        secret_name="aharush-tandem-lab01-gateway-operator-tls",
        installation_id="aharush-tandem-lab01",
    )
    secret["metadata"]["labels"][INSTALLATION_LABEL] = "aharush-tandem-someone-else"

    with pytest.raises(AdminFoundationError, match="not owned by this installation"):
        certificates._validate_existing_secret(
            secret,
            namespace="aharush-tandem-lab01-os",
            secret_name="aharush-tandem-lab01-gateway-operator-tls",
            installation_id="aharush-tandem-lab01",
        )
