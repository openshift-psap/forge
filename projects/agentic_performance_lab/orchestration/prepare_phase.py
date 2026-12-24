"""Install and verify the Agent Sandbox and OpenShell admin foundation."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from projects.agentic_performance_lab.toolbox.create_openshell_gateway_namespace import (
    main as create_gateway_namespace,
)
from projects.agentic_performance_lab.toolbox.install_agent_sandbox_controller import (
    main as install_controller,
)
from projects.agentic_performance_lab.toolbox.install_openshell_gateway import (
    main as install_gateway,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import main as plan_foundation
from projects.agentic_performance_lab.toolbox.verify_admin_foundation import (
    main as verify_foundation,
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


def run(*, review_sha256: str | None = None) -> int:
    """Apply only the first deployment checkpoint and persist its evidence."""
    artifact_dir = Path(env.ARTIFACT_DIR)
    readiness_path = artifact_dir / "readiness.json"
    output_dir = artifact_dir / "admin-foundation"
    install_report_path = output_dir / "admin-foundation-readiness.json"
    install_report_schema = "aharush-tandem/admin-foundation/v1"
    report: dict[str, Any] | None = None
    _write_json(
        readiness_path,
        {
            "schema": "aharush-tandem/readiness/v1",
            "status": "INSTALLING",
            "phase": "admin_foundation",
        },
    )
    try:
        _write_json(install_report_path, {"schema": install_report_schema, "status": "PLANNING"})
        if review_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", review_sha256):
            raise RuntimeError("review-sha256 must be the 64-character hash from the review report")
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

        cluster = {
            "kubeconfig": kubeconfig,
            "target_context": target["context"],
            "expected_api_server": target["expected_api_server"],
        }
        report = plan_foundation.run(
            **cluster,
            assets_dir=artifact_dir / "install-inputs",
            output_dir=output_dir,
            configuration=configuration,
            apply=apply_requested,
            review_sha256=review_sha256,
            allow_auto_apply=allow_auto_apply,
        )
        expected_status = "INSTALLING" if apply_requested else "REVIEW_READY"
        if report.get("status") != expected_status:
            raise RuntimeError(f"Unexpected admin foundation plan status: {report.get('status')}")

        if apply_requested:
            installation_id = report["installation_id"]
            namespaces = report["infrastructure_namespaces"]
            controller_name = f"{installation_id}-agent-sandbox-controller"
            release = f"{installation_id}-os"
            files = report["diff_files"]
            review = {
                "review_report": install_report_path,
                "review_sha256": report["review_sha256"],
            }

            install_controller.run(
                **cluster,
                **review,
                namespace=namespaces["controller"],
                controller_name=controller_name,
                manifest=Path(files["controller_install"]),
            )
            create_gateway_namespace.run(
                **cluster,
                **review,
                namespace=namespaces["gateway"],
                manifest=Path(files["foundation_namespaces"]),
            )
            install_gateway.run(
                **cluster,
                **review,
                namespace=namespaces["gateway"],
                release=release,
                chart=Path(files["patched_gateway_chart"]),
                values=Path(files["gateway_values"]),
                post_renderer=Path(files["gateway_post_renderer"]),
            )
            verification = verify_foundation.run(
                **cluster,
                installation_id=installation_id,
                controller_namespace=namespaces["controller"],
                controller_name=controller_name,
                gateway_namespace=namespaces["gateway"],
                gateway_name=f"{release}-openshell",
            )
            report = {**report, "status": "READY_ADMIN_FOUNDATION", "readiness": verification}
        _write_json(install_report_path, report)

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
        failure = {"status": "NOT_READY", "reason": str(exc)}
        _write_json(
            readiness_path,
            {"schema": "aharush-tandem/readiness/v1", "phase": "admin_foundation", **failure},
        )
        _write_json(
            install_report_path,
            {**(report or {}), "schema": install_report_schema, **failure},
        )
        raise RuntimeError(f"Admin foundation installation failed: {exc}") from exc

    print(f"Admin foundation {readiness['status']}: {readiness_path}")
    return 0
