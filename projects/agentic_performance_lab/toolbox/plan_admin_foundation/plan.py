"""Render and review the admin-foundation installation plan."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.assets import (
    AGENT_SANDBOX_ASSET,
    OPENSHELL_CHART_ASSET,
    OPENSHELL_WORKSPACE_CHART_ASSET,
    fetch_pinned_install_assets,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    FoundationPlan,
    FoundationTarget,
    _sha256,
    _write_json,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.gateway import render_gateway
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.inventory import (
    write_install_inventory,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    namespace_manifest,
    prefix_agent_sandbox_manifest,
    write_manifests,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    _verify_install_permissions,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.workspace import (
    gateway_network_policy_selector,
    openshell_backend_sandbox_name,
    openshell_sandbox_service_account_name,
    openshell_workspace_name,
    render_workspace,
)


def _resource_names(path: Path) -> list[dict[str, str]]:
    names = []
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not isinstance(document, dict):
            continue
        metadata = document.get("metadata") or {}
        resource = {
            "kind": str(document.get("kind") or ""),
            "namespace": str(metadata.get("namespace") or ""),
            "name": str(metadata.get("name") or ""),
        }
        helm_hook = (metadata.get("annotations") or {}).get("helm.sh/hook")
        if helm_hook:
            resource["helm_hook"] = str(helm_hook)
        names.append(resource)
    return names


def _verify_apply_review(
    *,
    apply: bool,
    provided_sha256: str | None,
    rendered_sha256: str,
    allow_auto_apply: bool,
) -> None:
    if not apply:
        return
    if not provided_sha256 and not allow_auto_apply:
        raise AdminFoundationError(
            "--apply requires --review-sha256 from a prior REVIEW_READY report"
        )
    if provided_sha256 and provided_sha256 != rendered_sha256:
        raise AdminFoundationError("rendered install diff changed after review")


def _review_digest(
    *,
    files: dict[str, str],
    pinned_assets: dict[str, Any],
    resource_names: dict[str, list[dict[str, str]]],
    target_server: str,
    target_identity: str,
    target_context: str,
    source_commit: str,
    installation_id: str,
    infrastructure_namespaces: dict[str, str],
) -> str:
    payload = {
        "files": files,
        "pinned_assets": pinned_assets,
        "resource_names": resource_names,
        "target": {
            "api_server": target_server,
            "context": target_context,
            "identity": target_identity,
        },
        "source_commit": source_commit,
        "installation_id": installation_id,
        "infrastructure_namespaces": infrastructure_namespaces,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def render_install_plan(target: FoundationTarget) -> FoundationPlan:
    """Fetch reviewed assets and render the controller, Gateway, and workspace manifests."""
    arguments = target.arguments
    config = target.configuration
    installation_id = target.installation_id
    namespaces = target.namespaces
    assets = fetch_pinned_install_assets(
        arguments.assets_dir,
        workspace_chart_sha256=config["sandbox"]["workspace_chart_sha256"],
    )
    agent_sandbox_manifest = assets[AGENT_SANDBOX_ASSET]
    gateway_chart = assets[OPENSHELL_CHART_ASSET]
    workspace_chart = assets[OPENSHELL_WORKSPACE_CHART_ASSET]
    controller_documents = prefix_agent_sandbox_manifest(
        agent_sandbox_manifest.read_text(encoding="utf-8"),
        installation_id=installation_id,
        controller_namespace=namespaces["controller"],
        controller_image=config["images"]["platform"]["agent_sandbox_controller"],
        controller_resources=config["resources"]["agent_sandbox_controller"],
    )
    gateway_namespace = namespace_manifest(namespaces["gateway"], installation_id)
    run_namespace = namespace_manifest(namespaces["run"], installation_id)
    output_dir = arguments.output_dir
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    controller_path = output_dir / "controller-install.yaml"
    namespace_path = output_dir / "foundation-namespaces.yaml"
    run_namespace_path = output_dir / "run-namespace.yaml"
    write_manifests(controller_path, controller_documents)
    write_manifests(namespace_path, [gateway_namespace])
    write_manifests(run_namespace_path, [run_namespace])

    review_dir = output_dir / "rendered-install-diff"
    sandbox_client_tls_secret = f"{installation_id}-sandbox-client-tls"
    gateway = render_gateway(
        chart=gateway_chart,
        output_dir=review_dir,
        installation_id=installation_id,
        namespace=namespaces["gateway"],
        sandbox_namespace=namespaces["run"],
        workspace_size=config["sandbox"]["workspace"]["size"],
        storage_class=target.storage_class,
        resources=config["resources"]["gateway"],
        client_ca_secret_name=f"{installation_id}-gateway-client-ca",
        sandbox_client_tls_secret_name=sandbox_client_tls_secret,
        platform_images=config["images"]["platform"],
    )
    gateway_release = f"{installation_id}-os"
    gateway_service = f"{gateway_release}-openshell"
    workspace_release = f"{installation_id}-workspace"
    sandbox_service_account = openshell_sandbox_service_account_name(gateway_release)
    gateway_pod_selector = gateway_network_policy_selector(
        gateway.documents,
        gateway_statefulset=gateway_service,
    )
    workspace = render_workspace(
        chart=workspace_chart,
        output_dir=review_dir / "workspace",
        release=workspace_release,
        namespace=namespaces["run"],
        gateway_namespace=namespaces["gateway"],
        gateway_service_account=f"{installation_id}-gateway",
        sandbox_service_account=sandbox_service_account,
        gateway_pod_selector=gateway_pod_selector,
    )
    workspace_name = openshell_workspace_name(installation_id)
    sandbox_name = openshell_backend_sandbox_name(installation_id)
    operator_secret_name = f"{installation_id}-gateway-operator-tls"
    client_ca_secret_name = f"{installation_id}-gateway-client-ca"
    gateway_client_config = {
        "auth_mode": "mtls-operator",
        "gateway_namespace": namespaces["gateway"],
        "gateway_service": gateway_service,
        "gateway_service_port": 8080,
        "operator_secret": operator_secret_name,
        "client_ca_secret": client_ca_secret_name,
        "sandbox_client_tls_secret": sandbox_client_tls_secret,
        "run_namespace": namespaces["run"],
        "workspace": workspace_name,
        "sandbox": sandbox_name,
        "sandbox_service_account": sandbox_service_account,
        "installation_id": installation_id,
    }
    runtime_workloads = {
        "network_policy_enforcement_confirmed": config["deployment"][
            "network_policy_enforcement_confirmed"
        ],
        "backend_sandbox": {
            "name": sandbox_name,
            "workspace": workspace_name,
            "service_account": sandbox_service_account,
            "image": config["sandbox"]["backend_image"],
            "workspace_size": config["sandbox"]["workspace"]["size"],
            "resources": config["sandbox"]["backend"]["resources"],
        },
    }
    install_inventory = write_install_inventory(
        output_dir=review_dir,
        installation_id=installation_id,
        agent_sandbox_manifest=agent_sandbox_manifest,
        gateway_chart=gateway_chart,
        gateway=gateway,
        workspace_chart=workspace_chart,
        workspace=workspace,
        gateway_client_config=gateway_client_config,
        runtime_workloads=runtime_workloads,
        runtime_managed_secrets=[
            {
                "kind": "Secret",
                "namespace": namespaces["gateway"],
                "name": operator_secret_name,
                "managed_by": "configure_openshell_gateway_auth",
                "removed_with_namespace": "gateway",
            },
            {
                "kind": "Secret",
                "namespace": namespaces["gateway"],
                "name": client_ca_secret_name,
                "managed_by": "configure_openshell_gateway_auth",
                "mounted_by": "OpenShell Gateway client CA only",
                "removed_with_namespace": "gateway",
            },
            {
                "kind": "Secret",
                "namespace": namespaces["gateway"],
                "name": sandbox_client_tls_secret,
                "managed_by": "OpenShell Gateway certgen hook",
                "mounted_by": "sandbox gateway CA projection",
                "removed_with_namespace": "gateway",
            },
            {
                "kind": "Secret",
                "namespace": namespaces["run"],
                "name": sandbox_client_tls_secret,
                "managed_by": "ensure_openshell_sandbox_gateway_ca",
                "contents": "ca.crt only",
                "removed_with_namespace": "run",
            },
        ],
        run_namespace_manifest=run_namespace_path,
        documents=[gateway_namespace, run_namespace, *controller_documents, *gateway.documents],
        apply_requested=arguments.apply,
    )
    diff_files = {
        "controller_install": str(controller_path),
        "foundation_namespaces": str(namespace_path),
        "run_namespace": str(run_namespace_path),
        **install_inventory["files"],
    }
    diff_digests = {
        key: _sha256(Path(path)) for key, path in diff_files.items() if Path(path).is_file()
    }
    names = {
        "controller_install": _resource_names(controller_path),
        "cluster_scoped": _resource_names(Path(install_inventory["files"]["cluster_scoped"])),
        "namespaced": _resource_names(Path(install_inventory["files"]["namespaced"])),
        "runtime_managed": [
            {key: value for key, value in secret.items() if key in {"kind", "namespace", "name"}}
            for secret in install_inventory["runtime_managed_secrets"]
        ],
    }
    infrastructure_namespaces = {
        role: namespaces[role] for role in ("controller", "gateway", "run")
    }
    review_sha256 = _review_digest(
        files=diff_digests,
        pinned_assets=install_inventory["versions"],
        resource_names=names,
        target_server=target.target_server,
        target_identity=target.target_identity,
        target_context=arguments.context,
        source_commit=target.source_commit,
        installation_id=installation_id,
        infrastructure_namespaces=infrastructure_namespaces,
    )
    report: dict[str, Any] = {
        "schema": "aharush-tandem/admin-foundation/v1",
        "status": "REVIEW_READY",
        "installation_id": installation_id,
        "infrastructure_namespaces": infrastructure_namespaces,
        "target": {
            "api_server": target.target_server,
            "context": arguments.context,
            "identity": target.target_identity,
        },
        "source": {
            "git_commit": target.source_commit,
            "working_tree_clean": target.source_tree_clean,
        },
        "resolved_storage_class": target.storage_class,
        "workspace_release": workspace_release,
        "gateway_client_config": gateway_client_config,
        "runtime_workloads": runtime_workloads,
        "pinned_assets": install_inventory["versions"],
        "resource_names": names,
        "diff_files": diff_files,
        "sha256": diff_digests,
        "review_sha256": review_sha256,
        "apply_requested": arguments.apply,
    }
    _write_json(output_dir / "admin-foundation-review.json", report)
    return FoundationPlan(
        target=target,
        output_dir=output_dir,
        install_inventory=install_inventory,
        report=report,
    )


def verify_install_plan(plan: FoundationPlan, *, allow_auto_apply: bool = False) -> FoundationPlan:
    """Check the rendered permissions and review hash before any cluster mutation."""
    arguments = plan.target.arguments
    if arguments.apply:
        permission_resources = (
            _resource_names(plan.output_dir / "controller-install.yaml")
            + _resource_names(Path(plan.install_inventory["files"]["cluster_scoped"]))
            + _resource_names(Path(plan.install_inventory["files"]["namespaced"]))
            + [
                {
                    "kind": "Secret",
                    "namespace": secret["namespace"],
                    "name": secret["name"],
                }
                for secret in plan.install_inventory["secrets_created_by_helm"]
            ]
        )
        _verify_install_permissions(
            oc=plan.target.oc,
            resources=permission_resources,
            gateway_namespace=plan.target.namespaces["gateway"],
            helm_release_namespaces=(
                plan.target.namespaces["gateway"],
                plan.target.namespaces["run"],
            ),
        )
    _verify_apply_review(
        apply=arguments.apply,
        provided_sha256=arguments.review_sha256,
        rendered_sha256=plan.report["review_sha256"],
        # Until an operator records the first downloaded workspace-chart digest,
        # require the render-only review before applying that registry artifact.
        allow_auto_apply=(
            allow_auto_apply
            and plan.target.configuration["sandbox"]["workspace_chart_sha256"] is not None
        ),
    )
    if not arguments.apply:
        return plan

    report = {**plan.report, "status": "INSTALLING"}
    _write_json(plan.output_dir / "admin-foundation-readiness.json", report)
    return replace(plan, report=report)
