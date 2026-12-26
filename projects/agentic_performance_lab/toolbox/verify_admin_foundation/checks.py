"""Validate the generated OpenShell TLS certificate bundles."""

from __future__ import annotations

import base64
import binascii
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any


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
