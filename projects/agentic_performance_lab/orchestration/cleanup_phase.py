"""Remove and verify the Agent Sandbox and OpenShell admin foundation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from projects.agentic_performance_lab.toolbox.delete_openshell_backend_sandbox import (
    main as delete_backend_sandbox,
)
from projects.agentic_performance_lab.toolbox.delete_openshell_gateway_namespace import (
    main as delete_gateway_namespace,
)
from projects.agentic_performance_lab.toolbox.delete_openshell_run_namespace import (
    main as delete_run_namespace,
)
from projects.agentic_performance_lab.toolbox.delete_openshell_workspace import (
    main as delete_workspace,
)
from projects.agentic_performance_lab.toolbox.plan_admin_cleanup import main as plan_cleanup
from projects.agentic_performance_lab.toolbox.uninstall_agent_sandbox_controller import (
    main as uninstall_controller,
)
from projects.agentic_performance_lab.toolbox.uninstall_openshell_gateway import (
    main as uninstall_gateway,
)
from projects.agentic_performance_lab.toolbox.uninstall_openshell_workspace import (
    main as uninstall_workspace,
)
from projects.agentic_performance_lab.toolbox.verify_admin_foundation_cleanup import (
    main as verify_cleanup,
)
from projects.core.library import config, env


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def run(*, install_report: str | Path, review_sha256: str) -> int:
    """Remove only the reviewed admin foundation from its original explicit target."""
    artifact_dir = Path(env.ARTIFACT_DIR)
    readiness_path = artifact_dir / "readiness.json"
    output_dir = artifact_dir / "admin-foundation-cleanup"
    cleanup_report_path = output_dir / "cleanup-readiness.json"
    install_report = Path(install_report)
    _write_json(
        readiness_path,
        {
            "schema": "aharush-tandem/readiness/v1",
            "status": "CLEANING",
            "phase": "admin_foundation_cleanup",
        },
    )
    try:
        _write_json(
            cleanup_report_path,
            {"schema": "aharush-tandem/admin-foundation-cleanup/v1", "status": "PLANNING"},
        )
        if not install_report.is_absolute() or not install_report.is_file():
            raise RuntimeError("install report must be an existing absolute path")
        deployment = config.project.get_config("deployment")
        if (
            not isinstance(deployment, dict)
            or deployment.get("cluster_scoped_install_authorized") is not True
        ):
            raise RuntimeError(
                "deployment.cluster_scoped_install_authorized must be true before cleanup"
            )
        target = config.project.get_config("target")
        required_target_keys = ("kubeconfig", "context", "expected_api_server")
        if not isinstance(target, dict) or not all(
            isinstance(target.get(key), str) and target[key] for key in required_target_keys
        ):
            raise RuntimeError(
                "Provide an explicit kubeconfig, context and API server before cleanup."
            )
        kubeconfig = Path(target["kubeconfig"])
        if not kubeconfig.is_absolute():
            raise RuntimeError("target kubeconfig path must be absolute")
        if len(review_sha256) != 64 or any(
            character not in "0123456789abcdef" for character in review_sha256
        ):
            raise RuntimeError("review-sha256 must be the 64-character install review hash")

        install_document = json.loads(install_report.read_text(encoding="utf-8"))

        cluster = {
            "kubeconfig": kubeconfig,
            "target_context": target["context"],
            "expected_api_server": target["expected_api_server"],
            "install_report": install_report,
            "review_sha256": review_sha256,
        }
        cleanup_plan_path = output_dir / "cleanup-plan.json"
        plan = plan_cleanup.run(**cluster, output_report=cleanup_plan_path)
        namespaces = plan["infrastructure_namespaces"]
        installation_id = plan["installation_id"]
        release = f"{installation_id}-os"

        if plan.get("workspace_release"):
            gateway_cleanup = plan.get("gateway_workspace_cleanup") or {}
            if gateway_cleanup.get("workspace_present") or gateway_cleanup.get("sandbox_present"):
                files = install_document["diff_files"]
                gateway_access = {
                    **cluster,
                    "gateway_client_config": Path(files["gateway_client_config"]),
                    "runtime_workloads": Path(files["runtime_workloads"]),
                }
                delete_backend_sandbox.run(**gateway_access)
                delete_workspace.run(**gateway_access)
            uninstall_workspace.run(
                **cluster,
                namespace=namespaces["run"],
                release=plan["workspace_release"],
            )
            delete_run_namespace.run(
                **cluster,
                namespace=namespaces["run"],
            )

        uninstall_gateway.run(
            **cluster,
            namespace=namespaces["gateway"],
            release=release,
        )
        delete_gateway_namespace.run(**cluster, namespace=namespaces["gateway"])
        uninstall_controller.run(**cluster, namespace=namespaces["controller"])
        report = verify_cleanup.run(
            **cluster,
            cleanup_plan_report=cleanup_plan_path,
            cleanup_report=cleanup_report_path,
        )
        _write_json(
            readiness_path,
            {
                "schema": "aharush-tandem/readiness/v1",
                "status": report["status"],
                "phase": "admin_foundation_cleanup",
                "installation_id": installation_id,
                "review_sha256": review_sha256,
                "source_install_report": str(install_report),
                "cleanup_report": str(cleanup_report_path),
                "retained_shared_crd": report["retained_shared_crd"],
                "workspace_release_removed": report.get("workspace_release_removed", True),
            },
        )
    except Exception as exc:
        failure = {"status": "NOT_READY", "reason": str(exc)}
        _write_json(
            readiness_path,
            {
                "schema": "aharush-tandem/readiness/v1",
                "phase": "admin_foundation_cleanup",
                **failure,
            },
        )
        _write_json(
            cleanup_report_path,
            {"schema": "aharush-tandem/admin-foundation-cleanup/v1", **failure},
        )
        raise RuntimeError(f"Admin foundation cleanup failed: {exc}") from exc

    print(f"Admin foundation {report['status']}: {readiness_path}")
    return 0
