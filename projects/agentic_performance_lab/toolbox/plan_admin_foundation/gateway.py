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


@dataclass(frozen=True)
class RenderedGateway:
    """The exact Helm inputs and manifests used to review the Gateway install."""

    chart: Path
    values: Path
    operator_values: Path
    post_renderer: Path
    documents: tuple[Manifest, ...]


def write_post_renderer(
    path: Path, installation_id: str, namespace: str, sandbox_namespace: str
) -> None:
    template = Template((_TEMPLATES / "gateway-post-renderer.py.in").read_text(encoding="utf-8"))
    path.write_text(
        template.substitute(
            python=sys.executable,
            installation_id=repr(installation_id),
            certgen_resources=repr(CERTGEN_RESOURCES),
            cluster_scoped_kinds=repr(sorted(CLUSTER_SCOPED_KINDS)),
            namespace=repr(namespace),
            sandbox_namespace=repr(sandbox_namespace),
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
    sandbox_namespace: str,
    workspace_size: str,
    storage_class: str | None,
    resources: Mapping[str, Mapping[str, str]],
    client_ca_secret_name: str,
    sandbox_client_tls_secret_name: str,
    platform_images: Mapping[str, str],
) -> dict[str, Any]:
    for boundary in ("requests", "limits"):
        if not all(resources[boundary].get(key) for key in ("cpu", "memory")):
            raise InstallRenderError(
                f"Gateway resources require {boundary}.cpu and {boundary}.memory"
            )
    values = yaml.safe_load((_TEMPLATES / "gateway-values.yaml").read_text(encoding="utf-8"))
    values["installationId"] = installation_id
    values["rbac"]["clusterScoped"].update(
        clusterRoleName=f"{installation_id}-node-reader",
        clusterRoleBindingName=f"{installation_id}-node-reader",
    )
    values["serviceAccount"]["name"] = f"{installation_id}-gateway"
    values["server"].update(
        sandboxNamespace=sandbox_namespace,
        dataStorageClass=storage_class or "",
        workspaceDefaultStorageSize=workspace_size,
        tls={
            "enableMtls": False,
            "clientTlsSecretName": sandbox_client_tls_secret_name,
        },
    )
    values["gatewayConfig"]["openshell.gateway"]["mtls_auth"]["operator_enabled"] = False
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

    if not client_ca_secret_name.startswith("aharush-tandem-"):
        raise InstallRenderError("Gateway client CA Secret must use the aharush-tandem prefix")
    if not sandbox_client_tls_secret_name.startswith("aharush-tandem-"):
        raise InstallRenderError(
            "sandbox client TLS Secret must use the aharush-tandem prefix"
        )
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
    sandbox_namespace: str,
    workspace_size: str,
    storage_class: str | None,
    resources: Mapping[str, Mapping[str, str]],
    client_ca_secret_name: str,
    sandbox_client_tls_secret_name: str,
    platform_images: Mapping[str, str],
) -> RenderedGateway:
    values = _gateway_values(
        installation_id=installation_id,
        namespace=namespace,
        sandbox_namespace=sandbox_namespace,
        workspace_size=workspace_size,
        storage_class=storage_class,
        resources=resources,
        client_ca_secret_name=client_ca_secret_name,
        sandbox_client_tls_secret_name=sandbox_client_tls_secret_name,
        platform_images=platform_images,
    )
    operator_values = yaml.safe_load(yaml.safe_dump(values))
    operator_values["server"]["tls"] = {
        "enableMtls": True,
        "clientCaSecretName": client_ca_secret_name,
        "clientTlsSecretName": sandbox_client_tls_secret_name,
    }
    operator_values["gatewayConfig"]["openshell.gateway"]["mtls_auth"]["operator_enabled"] = True
    operator_values["pkiInitJob"] = {"enabled": False}
    patched_chart = prepare_gateway_chart(chart, output_dir, installation_id)
    values_dir = output_dir / "values"
    values_dir.mkdir(mode=0o700, exist_ok=True)
    values_path = values_dir / "gateway-values.yaml"
    operator_values_path = values_dir / "gateway-operator-values.yaml"
    post_renderer = output_dir / "gateway-post-renderer.py"
    write_post_renderer(post_renderer, installation_id, namespace, sandbox_namespace)
    values_path.write_text(yaml.safe_dump(values, sort_keys=True), encoding="utf-8")
    operator_values_path.write_text(
        yaml.safe_dump(operator_values, sort_keys=True), encoding="utf-8"
    )
    os.chmod(values_path, 0o600)
    os.chmod(operator_values_path, 0o600)

    release = f"{installation_id}-os"
    documents = _render_helm(patched_chart, release, namespace, operator_values_path, post_renderer)
    for document in documents:
        if document.get("kind") in CLUSTER_SCOPED_KINDS:
            continue
        metadata = document.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise InstallRenderError("rendered resource metadata must be a mapping")
        metadata.setdefault("namespace", namespace)
    return RenderedGateway(
        chart=patched_chart,
        values=values_path,
        operator_values=operator_values_path,
        post_renderer=post_renderer,
        documents=tuple(documents),
    )
