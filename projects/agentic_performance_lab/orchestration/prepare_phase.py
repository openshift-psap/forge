"""Install and verify the Agent Sandbox and OpenShell admin foundation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from projects.agentic_performance_lab.toolbox.install_admin_foundation.main import (
    run as install_admin_foundation,
)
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
    _write_json(
        readiness_path,
        {
            "schema": "aharush-tandem/readiness/v1",
            "status": "INSTALLING",
            "phase": "admin_foundation",
        },
    )
    try:
        target = config.project.get_config("target")
        required_target_keys = ("kubeconfig", "context", "expected_api_server")
        if not isinstance(target, dict) or not all(
            isinstance(target.get(key), str) and target[key] for key in required_target_keys
        ):
            raise RuntimeError(
                "Provide an explicit kubeconfig, context and API server before prepare."
            )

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

        configuration = _configuration()
        deployment = configuration.get("deployment")
        if not isinstance(deployment, dict):
            raise RuntimeError("deployment configuration must be a mapping")
        apply_requested = deployment.get("apply")
        allow_auto_apply = deployment.get("allow_auto_apply")
        if type(apply_requested) is not bool:
            raise RuntimeError("deployment.apply must be a boolean")
        if type(allow_auto_apply) is not bool:
            raise RuntimeError("deployment.allow_auto_apply must be a boolean")

        result = install_admin_foundation(
            kubeconfig=kubeconfig,
            target_context=target["context"],
            expected_api_server=target["expected_api_server"],
            assets_dir=artifact_dir / "install-inputs",
            output_dir=artifact_dir / "admin-foundation",
            configuration=configuration,
            apply=apply_requested,
            allow_auto_apply=allow_auto_apply,
        )
        report = result.report
        expected_status = "READY_ADMIN_FOUNDATION" if apply_requested else "REVIEW_READY"
        if report.get("status") != expected_status:
            raise RuntimeError(
                f"Admin foundation returned unexpected status: {report.get('status')}"
            )

        readiness: dict[str, Any] = {
            "schema": "aharush-tandem/readiness/v1",
            "status": report["status"],
            "phase": "admin_foundation",
            "installation_id": report["installation_id"],
            "review_sha256": report["review_sha256"],
            "source": report["source"],
        }
        if apply_requested:
            readiness["readiness"] = report["readiness"]
            readiness["next_action"] = (
                "Configure Gateway authentication, create workload namespaces, and move "
                "the Gateway Sandbox scope and RBAC in the next phase."
            )
        else:
            readiness["next_action"] = (
                "Review the rendered admin-foundation plan before enabling deployment.apply."
            )
        _write_json(readiness_path, readiness)
    except Exception as exc:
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

    print(f"Admin foundation {readiness['status']}: {readiness_path}")
    return 0
