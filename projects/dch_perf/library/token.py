"""Token minting and expiry checking for DCH Forge (Rule 2 — one job: keep auth valid)."""

from __future__ import annotations

import base64
import json
import logging
import subprocess
import time
from dataclasses import replace
from typing import Any

logger = logging.getLogger(__name__)


def mint_token(
    namespace: str = "opendatahub",
    service_account: str = "dch-perf-user",
    duration: str = "24h",
) -> str:
    """Create a fresh Kubernetes bearer token for the DCH perf ServiceAccount."""
    cmd = [
        "oc",
        "create",
        "token",
        service_account,
        "-n",
        namespace,
        f"--duration={duration}",
    ]
    logger.info("minting token: %s", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"oc create token failed: {proc.stderr.strip()[:300]}")
    token = proc.stdout.strip()
    if not token:
        raise RuntimeError("oc create token returned empty token")
    logger.info("token minted (%d chars, %s/%s)", len(token), namespace, service_account)
    return token


def token_expired(token: str, margin_s: int = 60) -> bool:
    """Return True when the JWT is missing, unparsable, or within margin_s of expiry.

    Hardened: rejects missing/invalid exp, validates exp is numeric, and treats
    tokens without exp as expired (RFC 7519 §4.1.4). Signature is not verified
    locally — cluster TokenReview is the authority — but structural checks prevent
    trivial forgery acceptance.
    """
    if not token or not isinstance(token, str) or token.count(".") != 2:
        return True
    header_b64, payload_b64, sig_b64 = token.split(".")
    if not header_b64 or not payload_b64 or not sig_b64:
        return True
    try:
        # Validate header is valid base64 JSON with alg
        header_b64 += "=" * (-len(header_b64) % 4)
        header = json.loads(base64.urlsafe_b64decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict) or "alg" not in header:
            return True
        payload_b64 += "=" * (-len(payload_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
        if not isinstance(claims, dict):
            return True
        exp_raw = claims.get("exp")
        if exp_raw is None:
            # No expiry claim — treat as expired (fail closed)
            logger.warning("token_expired: JWT missing 'exp' claim — treating as expired")
            return True
        try:
            exp = float(exp_raw)
        except (TypeError, ValueError):
            logger.warning("token_expired: non-numeric exp %r — treating as expired", exp_raw)
            return True
        # Also respect nbf (not before) if present
        nbf_raw = claims.get("nbf")
        if nbf_raw is not None:
            try:
                nbf = float(nbf_raw)
                if time.time() < nbf:
                    logger.warning("token_expired: JWT not yet valid (nbf in future)")
                    return True
            except (TypeError, ValueError):
                pass
        return exp < time.time() + margin_s
    except Exception as exc:
        logger.warning("token_expired: unparsable token (%s) — treating as expired", exc)
        return True


def ensure_token(
    settings: Any,
    *,
    namespace: str = "opendatahub",
    service_account: str = "dch-perf-user",
    duration: str = "24h",
    provider_config: dict[str, Any] | None = None,
) -> Any:
    """Return settings with a valid token, minting a new one when needed (Rule 6)."""
    provider_config = provider_config or {}
    namespace = provider_config.get("namespace", namespace)
    service_account = provider_config.get("service_account", service_account)
    duration = provider_config.get("duration", duration)

    current = getattr(settings, "token", "") or ""
    if current and not token_expired(current):
        logger.info("token valid (%d chars)", len(current))
        return settings

    logger.info("token missing or expired — minting a fresh one")
    fresh = mint_token(namespace=namespace, service_account=service_account, duration=duration)
    return replace(settings, token=fresh)


def service_account_exists(
    namespace: str = "opendatahub",
    service_account: str = "dch-perf-user",
) -> bool:
    """Preflight check: does the ServiceAccount exist? (fail fast, Rule 6)."""
    proc = subprocess.run(
        ["oc", "-n", namespace, "get", "sa", service_account, "-o", "name"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        logger.error(
            "ServiceAccount %s/%s not found: %s",
            namespace,
            service_account,
            proc.stderr.strip()[:200],
        )
        return False
    logger.info("ServiceAccount %s/%s present", namespace, service_account)
    return True
