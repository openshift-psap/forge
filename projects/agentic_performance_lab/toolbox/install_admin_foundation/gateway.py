"""Render the pinned OpenShell chart and write its Helm inputs."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any

import yaml

from .assets import CERTGEN_RESOURCES, prepare_gateway_chart
from .foundation import AdminFoundationError, InstallRenderError, _run
from .manifests import CLUSTER_SCOPED_KINDS, INSTALLATION_LABEL, Manifest

_TEMPLATES = Path(__file__).with_name("templates")
_RBAC_KINDS = {"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"}


@dataclass(frozen=True)
class RenderedGateway:
    """The exact Helm inputs and manifests used to review the Gateway install."""

    chart: Path
    values: Path
    rbac_values: Path
    post_renderer: Path
    documents: tuple[Manifest, ...]


def write_post_renderer(path: Path, installation_id: str, namespace: str) -> None:
    template = Template((_TEMPLATES / "gateway-post-renderer.py.in").read_text(encoding="utf-8"))
    path.write_text(
        template.substitute(
            python=sys.executable,
            installation_id=repr(installation_id),
            certgen_resources=repr(CERTGEN_RESOURCES),
            cluster_scoped_kinds=repr(sorted(CLUSTER_SCOPED_KINDS)),
            namespace=repr(namespace),
            installation_label=repr(INSTALLATION_LABEL),
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o700)


def _helm_image_values(image: str) -> dict[str, str]:
    if "@sha256:" not in image:
        raise InstallRenderError("OpenShell chart images must be digest-pinned")
    repository, digest = image.rsplit("@", 1)
    registry, _, path = repository.partition("/")
    if not registry or not path or not digest.startswith("sha256:"):
        raise InstallRenderError("invalid digest-pinned OpenShell image reference")
    return {"registry": registry, "repository": path, "tag": "", "digest": digest}


def _gateway_values(
    *,
    installation_id: str,
    namespace: str,
    workspace_size: str,
    storage_class: str | None,
    resources: Mapping[str, Mapping[str, str]],
    gateway_auth: Mapping[str, Any],
    platform_images: Mapping[str, str],
) -> dict[str, Any]:
    for boundary in ("requests", "limits"):
        if not all(resources[boundary].get(key) for key in ("cpu", "memory")):
            raise InstallRenderError(
                f"Gateway resources require {boundary}.cpu and {boundary}.memory"
            )
    auth_mode = gateway_auth.get("mode")
    if auth_mode not in {"oidc", "mtls"}:
        raise InstallRenderError("gateway auth mode must be oidc or mtls")

    values = yaml.safe_load((_TEMPLATES / "gateway-values.yaml").read_text(encoding="utf-8"))
    values["installationId"] = installation_id
    values["rbac"]["clusterScoped"].update(
        clusterRoleName=f"{installation_id}-node-reader",
        clusterRoleBindingName=f"{installation_id}-node-reader",
    )
    values["serviceAccount"]["name"] = f"{installation_id}-gateway"
    values["server"].update(
        # The workload namespace belongs to the next deployment phase.
        sandboxNamespace=namespace,
        dataStorageClass=storage_class or "",
        workspaceDefaultStorageSize=workspace_size,
        tls={"enableMtls": auth_mode == "mtls"},
    )
    values["resources"] = {key: dict(resources[key]) for key in ("requests", "limits")}
    values["pkiInitJob"] = {"resources": CERTGEN_RESOURCES}
    for section, image_key in (
        ("gateway", "openshell_gateway"),
        ("supervisor", "openshell_supervisor"),
        ("sandboxRuntime", "openshell_sandbox_runtime"),
        ("sandbox", "openshell_default_sandbox"),
    ):
        if image_key not in platform_images:
            raise InstallRenderError(f"missing pinned platform image: {image_key}")
        image = _helm_image_values(platform_images[image_key])
        if section == "sandbox":
            # The chart's sandboxImage helper uses repository without joining a registry field.
            registry = image.pop("registry")
            image["repository"] = f"{registry}/{image['repository']}"
        values[section] = {"image": image}

    if auth_mode == "oidc":
        issuer = gateway_auth.get("issuer")
        client_id = gateway_auth.get("client_id")
        audience = gateway_auth.get("audience")
        if not all(isinstance(value, str) and value for value in (issuer, client_id, audience)):
            raise InstallRenderError(
                "OIDC gateway rendering requires issuer, client ID and audience"
            )
        values["server"]["tls"]["clientCaSecretName"] = ""
        values["gatewayConfig"]["openshell.gateway"]["oidc"] = {
            "issuer": issuer,
            "audience": audience,
            "roles_claim": "roles",
            "admin_role": "openshell-admin",
            "user_role": "openshell-user",
        }
    return values


def _render_helm(
    chart: Path, release: str, namespace: str, values: Path, post_renderer: Path
) -> list[Manifest]:
    command = [
        "helm",
        "template",
        release,
        str(chart),
        "--namespace",
        namespace,
        "--values",
        str(values),
        "--post-renderer",
        str(post_renderer),
        # Offline review has no cluster. The actual Helm install checks the CRD.
        "--set",
        "agentSandbox.preflight.enabled=false",
    ]
    try:
        output = _run(command, timeout=180)
    except AdminFoundationError as exc:
        raise InstallRenderError(f"Helm could not render pinned chart {chart.name}: {exc}") from exc
    try:
        return [item for item in yaml.safe_load_all(output) if isinstance(item, dict)]
    except yaml.YAMLError as exc:
        raise InstallRenderError(f"Helm output for {chart.name} was invalid YAML") from exc


def render_gateway(
    *,
    chart: Path,
    output_dir: Path,
    installation_id: str,
    namespace: str,
    workspace_size: str,
    storage_class: str | None,
    resources: Mapping[str, Mapping[str, str]],
    gateway_auth: Mapping[str, Any],
    platform_images: Mapping[str, str],
) -> RenderedGateway:
    values = _gateway_values(
        installation_id=installation_id,
        namespace=namespace,
        workspace_size=workspace_size,
        storage_class=storage_class,
        resources=resources,
        gateway_auth=gateway_auth,
        platform_images=platform_images,
    )
    # Review the workload and chart RBAC independently using the same Helm inputs.
    rbac_values = {
        **values,
        "rbac": {
            "create": True,
            "clusterScoped": {**values["rbac"]["clusterScoped"], "create": True},
        },
    }
    patched_chart = prepare_gateway_chart(chart, output_dir, installation_id)
    values_dir = output_dir / "values"
    values_dir.mkdir(mode=0o700, exist_ok=True)
    values_path = values_dir / "gateway-values.yaml"
    rbac_values_path = values_dir / "gateway-rbac-values.yaml"
    post_renderer = output_dir / "gateway-post-renderer.py"
    write_post_renderer(post_renderer, installation_id, namespace)
    for path, payload in ((values_path, values), (rbac_values_path, rbac_values)):
        path.write_text(yaml.safe_dump(payload, sort_keys=True), encoding="utf-8")
        os.chmod(path, 0o600)

    release = f"{installation_id}-os"
    workload_documents = _render_helm(patched_chart, release, namespace, values_path, post_renderer)
    for document in workload_documents:
        if document.get("kind") in CLUSTER_SCOPED_KINDS:
            continue
        metadata = document.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise InstallRenderError("rendered resource metadata must be a mapping")
        metadata.setdefault("namespace", namespace)
    rbac = _render_helm(patched_chart, release, namespace, rbac_values_path, post_renderer)
    return RenderedGateway(
        chart=patched_chart,
        values=values_path,
        rbac_values=rbac_values_path,
        post_renderer=post_renderer,
        documents=tuple(item for item in rbac if item.get("kind") in _RBAC_KINDS)
        + tuple(workload_documents),
    )
