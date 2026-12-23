"""Install and verify the Agent Sandbox and OpenShell admin foundation."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from projects.agentic_performance_lab import bootstrap_admin
from projects.core.library import config, env


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _configuration() -> dict[str, Any]:
    return {
        key: config.project.get_config(key)
        for key in ("deployment", "gateway_auth", "images", "resources", "sandbox")
    }


def run() -> int:
    """Apply only the first deployment checkpoint and persist its evidence."""
    artifact_dir = Path(env.ARTIFACT_DIR)
    readiness_path = artifact_dir / "readiness.json"
    target = config.project.get_config("target")
    required_target_keys = ("kubeconfig", "context", "expected_api_server")
    if not isinstance(target, dict) or not all(
        isinstance(target.get(key), str) and target[key] for key in required_target_keys
    ):
        reason = "Provide an explicit kubeconfig, context and API server before prepare."
        _write_json(
            readiness_path,
            {"schema": "aharush-tandem/readiness/v1", "status": "NOT_READY", "reason": reason},
        )
        raise RuntimeError(reason)

    kubeconfig = Path(target["kubeconfig"])
    if not kubeconfig.is_absolute():
        raise RuntimeError("target kubeconfig path must be absolute")
    api_server = urlsplit(target["expected_api_server"])
    if (
        api_server.scheme != "https"
        or not api_server.hostname
        or api_server.username
        or api_server.password
        or api_server.query
        or api_server.fragment
    ):
        raise RuntimeError("expected API server must be a credential-free HTTPS URL")

    arguments = argparse.Namespace(
        kubeconfig=kubeconfig,
        context=target["context"],
        expected_api_server=target["expected_api_server"],
        assets_dir=artifact_dir / "install-inputs",
        output_dir=artifact_dir / "admin-foundation",
        apply=True,
        review_sha256=None,
    )
    try:
        report = bootstrap_admin.bootstrap(
            arguments=arguments,
            configuration=_configuration(),
            allow_auto_apply=True,
        )
    except (
        bootstrap_admin.AdminBootstrapError,
        bootstrap_admin.installer.InstallRenderError,
        OSError,
        ValueError,
        KeyError,
    ) as exc:
        _write_json(
            readiness_path,
            {
                "schema": "aharush-tandem/readiness/v1",
                "status": "NOT_READY",
                "phase": "admin_foundation",
                "reason": str(exc),
            },
        )
        raise RuntimeError(f"Admin foundation installation failed: {exc}") from exc

    if report.get("status") != "READY_ADMIN_FOUNDATION":
        reason = f"Admin foundation returned unexpected status: {report.get('status')}"
        _write_json(
            readiness_path,
            {
                "schema": "aharush-tandem/readiness/v1",
                "status": "NOT_READY",
                "phase": "admin_foundation",
                "reason": reason,
            },
        )
        raise RuntimeError(reason)

    _write_json(
        readiness_path,
        {
            "schema": "aharush-tandem/readiness/v1",
            "status": report["status"],
            "phase": "admin_foundation",
            "installation_id": report["installation_id"],
            "review_sha256": report["review_sha256"],
            "readiness": report["readiness"],
            "next_action": "Add Gateway authentication and workload namespaces in the next phase.",
        },
    )
    print(f"Admin foundation ready: {readiness_path}")
    return 0
