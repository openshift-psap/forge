"""Create and validate a temporary OpenShell Gateway operator identity."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    INSTALLATION_LABEL,
)
from projects.core.dsl.utils.k8s import oc as run_oc

_SECRET_LABEL = "app.kubernetes.io/managed-by"
_SECRET_TYPE = "kubernetes.io/tls"
_CERTIFICATE_LIFETIME = timedelta(days=30)


def _new_operator_secret(
    *,
    namespace: str,
    secret_name: str,
    installation_id: str,
) -> tuple[dict[str, Any], datetime]:
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"{installation_id}-gateway-test-ca")]
    )
    ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + _CERTIFICATE_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=None,
                decipher_only=None,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    operator_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    operator_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"{installation_id}-forge-test-operator"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "operator"),
        ]
    )
    operator_certificate = (
        x509.CertificateBuilder()
        .subject_name(operator_subject)
        .issuer_name(ca_certificate.subject)
        .public_key(operator_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + _CERTIFICATE_LIFETIME)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    certificate_bytes = operator_certificate.public_bytes(serialization.Encoding.PEM)
    key_bytes = operator_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    ca_bytes = ca_certificate.public_bytes(serialization.Encoding.PEM)
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {
                INSTALLATION_LABEL: installation_id,
                _SECRET_LABEL: "forge",
                "forge.openshift.io/component": "test-gateway-operator",
            },
        },
        "type": _SECRET_TYPE,
        "data": {
            "forge-ca.crt": base64.b64encode(ca_bytes).decode("ascii"),
            "tls.crt": base64.b64encode(certificate_bytes).decode("ascii"),
            "tls.key": base64.b64encode(key_bytes).decode("ascii"),
        },
    }
    return secret, operator_certificate.not_valid_after_utc


def _new_client_ca_secret(
    *, namespace: str, secret_name: str, installation_id: str, ca_bundle: bytes
) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": secret_name,
            "namespace": namespace,
            "labels": {
                INSTALLATION_LABEL: installation_id,
                _SECRET_LABEL: "forge",
                "forge.openshift.io/component": "test-gateway-client-ca",
            },
        },
        "type": "Opaque",
        "data": {"ca.crt": base64.b64encode(ca_bundle).decode("ascii")},
    }


def _secret_bytes(secret: dict[str, Any], key: str) -> bytes:
    try:
        value = secret["data"][key]
        if not isinstance(value, str):
            raise TypeError
        return base64.b64decode(value, validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise AdminFoundationError("Gateway operator Secret has invalid certificate data") from exc


def _validate_existing_secret(
    secret: dict[str, Any], *, namespace: str, secret_name: str, installation_id: str
) -> datetime | None:
    metadata = secret.get("metadata") or {}
    labels = metadata.get("labels") or {}
    if (
        metadata.get("name") != secret_name
        or metadata.get("namespace") != namespace
        or labels.get(INSTALLATION_LABEL) != installation_id
        or labels.get(_SECRET_LABEL) != "forge"
        or secret.get("type") != _SECRET_TYPE
    ):
        raise AdminFoundationError(
            "existing Gateway operator Secret is not owned by this installation"
        )

    try:
        ca_certificate = x509.load_pem_x509_certificate(_secret_bytes(secret, "forge-ca.crt"))
        operator_certificate = x509.load_pem_x509_certificate(_secret_bytes(secret, "tls.crt"))
        operator_key = serialization.load_pem_private_key(
            _secret_bytes(secret, "tls.key"), password=None
        )
        constraints = ca_certificate.extensions.get_extension_for_class(x509.BasicConstraints).value
        usage = operator_certificate.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        organizational_units = operator_certificate.subject.get_attributes_for_oid(
            NameOID.ORGANIZATIONAL_UNIT_NAME
        )
        if (
            not constraints.ca
            or ca_certificate.issuer != ca_certificate.subject
            or operator_certificate.issuer != ca_certificate.subject
            or not any(item.value == "operator" for item in organizational_units)
            or ExtendedKeyUsageOID.CLIENT_AUTH not in usage
            or operator_key.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            != operator_certificate.public_key().public_bytes(
                serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
        ):
            raise AdminFoundationError(
                "existing Gateway operator certificate is not a valid operator identity"
            )
        public_key = ca_certificate.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise AdminFoundationError("existing Gateway operator CA must use RSA")
        public_key.verify(
            operator_certificate.signature,
            operator_certificate.tbs_certificate_bytes,
            padding.PKCS1v15(),
            operator_certificate.signature_hash_algorithm,
        )
        public_key.verify(
            ca_certificate.signature,
            ca_certificate.tbs_certificate_bytes,
            padding.PKCS1v15(),
            ca_certificate.signature_hash_algorithm,
        )
    except AdminFoundationError:
        raise
    except Exception as exc:
        raise AdminFoundationError(
            "existing Gateway operator Secret contains an invalid certificate"
        ) from exc

    now = datetime.now(UTC)
    if ca_certificate.not_valid_after_utc <= now or operator_certificate.not_valid_after_utc <= now:
        return None
    if ca_certificate.not_valid_before_utc > now or operator_certificate.not_valid_before_utc > now:
        raise AdminFoundationError("existing Gateway operator certificate is not yet valid")
    return operator_certificate.not_valid_after_utc


def _read_secret_document(
    oc: list[str], *, namespace: str, secret_name: str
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
        raise AdminFoundationError("could not inspect a Gateway authentication Secret")
    if not result.stdout.strip():
        return None
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AdminFoundationError("target returned invalid Gateway Secret JSON") from exc
    if not isinstance(document, dict):
        raise AdminFoundationError("target returned an unexpected Gateway Secret value")
    return document


def _validate_client_ca_secret(
    secret: dict[str, Any], *, namespace: str, secret_name: str, installation_id: str
) -> bytes:
    metadata = secret.get("metadata") or {}
    labels = metadata.get("labels") or {}
    if (
        metadata.get("name") != secret_name
        or metadata.get("namespace") != namespace
        or labels.get(INSTALLATION_LABEL) != installation_id
        or labels.get(_SECRET_LABEL) != "forge"
        or secret.get("type") != "Opaque"
    ):
        raise AdminFoundationError(
            "existing Gateway client CA Secret is not owned by this installation"
        )
    return _secret_bytes(secret, "ca.crt")


def ensure_operator_secret(
    *,
    oc: list[str],
    namespace: str,
    secret_name: str,
    client_ca_secret_name: str,
    installation_id: str,
) -> tuple[datetime, bool]:
    """Create the operator identity if absent or expired and apply it without logging data."""
    try:
        server_ca_result = run_oc(
            *oc[1:],
            "get",
            "secret",
            "openshell-server-tls",
            "--namespace",
            namespace,
            "--output=jsonpath={.data.ca\\.crt}",
            check=False,
            log_stdout=False,
            log_stderr=False,
            handled_secretly=True,
        )
        if not server_ca_result.success:
            raise AdminFoundationError("could not read the Gateway's generated CA certificate")
        gateway_server_ca = base64.b64decode(server_ca_result.stdout, validate=True)
        x509.load_pem_x509_certificate(gateway_server_ca)
    except (AdminFoundationError, ValueError, TypeError) as exc:
        raise AdminFoundationError("could not read the Gateway's generated CA certificate") from exc

    existing = _read_secret_document(oc, namespace=namespace, secret_name=secret_name)
    operator_secret: dict[str, Any] | None = None
    if existing is not None:
        valid_until = _validate_existing_secret(
            existing,
            namespace=namespace,
            secret_name=secret_name,
            installation_id=installation_id,
        )
        if valid_until is not None:
            operator_secret = existing

    if operator_secret is None:
        operator_secret, valid_until = _new_operator_secret(
            namespace=namespace,
            secret_name=secret_name,
            installation_id=installation_id,
        )
        operator_ca = _secret_bytes(operator_secret, "forge-ca.crt")
    else:
        operator_ca = _secret_bytes(operator_secret, "forge-ca.crt")

    ca_bundle = operator_ca.rstrip() + b"\n" + gateway_server_ca.strip() + b"\n"
    client_ca_secret = _read_secret_document(
        oc, namespace=namespace, secret_name=client_ca_secret_name
    )
    resources_to_apply: list[dict[str, Any]] = []
    if existing is None or operator_secret is not existing:
        resources_to_apply.append(operator_secret)
    if client_ca_secret is None:
        resources_to_apply.append(
            _new_client_ca_secret(
                namespace=namespace,
                secret_name=client_ca_secret_name,
                installation_id=installation_id,
                ca_bundle=ca_bundle,
            )
        )
    else:
        existing_ca_bundle = _validate_client_ca_secret(
            client_ca_secret,
            namespace=namespace,
            secret_name=client_ca_secret_name,
            installation_id=installation_id,
        )
        if existing_ca_bundle != ca_bundle:
            resources_to_apply.append(
                _new_client_ca_secret(
                    namespace=namespace,
                    secret_name=client_ca_secret_name,
                    installation_id=installation_id,
                    ca_bundle=ca_bundle,
                )
            )

    if not resources_to_apply:
        return valid_until, False

    applied = run_oc(
        *oc[1:],
        "apply",
        "--filename",
        "-",
        input_text=yaml.safe_dump_all(resources_to_apply, sort_keys=True),
        check=False,
        log_stdout=False,
        log_stderr=False,
        handled_secretly=True,
    )
    if not applied.success:
        raise AdminFoundationError("could not apply the Gateway authentication Secrets")
    return valid_until, True
