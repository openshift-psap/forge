"""Render the pinned OpenShell workspace chart for the run namespace."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from .foundation import AdminFoundationError, InstallRenderError, _run
from .manifests import Manifest


def openshell_workspace_name(installation_id: str) -> str:
    """Return a stable Forge workspace name within OpenShell's 19-character limit."""
    suffix = hashlib.sha256(installation_id.encode("utf-8")).hexdigest()[:4]
    return f"aharush-tandem-{suffix}"


def openshell_backend_sandbox_name(installation_id: str) -> str:
    """Return a stable Forge backend sandbox name within OpenShell's 19-character limit."""
    suffix = hashlib.sha256(f"{installation_id}:backend".encode()).hexdigest()[:4]
    return f"aharush-tandem-{suffix}"


def openshell_sandbox_service_account_name(gateway_release: str) -> str:
    """Match the ServiceAccount name the OpenShell Gateway assigns to sandbox pods."""
    return f"{gateway_release}-openshell-sandbox"


def gateway_network_policy_selector(
    documents: Sequence[Manifest], *, gateway_statefulset: str
) -> dict[str, str]:
    """Select only Gateway pods using labels from the rendered Gateway StatefulSet."""
    for document in documents:
        metadata = document.get("metadata")
        if (
            document.get("kind") != "StatefulSet"
            or not isinstance(metadata, dict)
            or metadata.get("name") != gateway_statefulset
        ):
            continue
        spec = document.get("spec")
        template = spec.get("template") if isinstance(spec, dict) else None
        pod_metadata = template.get("metadata") if isinstance(template, dict) else None
        labels = pod_metadata.get("labels") if isinstance(pod_metadata, dict) else None
        selector_keys = ("app.kubernetes.io/name", "app.kubernetes.io/instance")
        if not isinstance(labels, dict) or any(key not in labels for key in selector_keys):
            raise InstallRenderError("rendered Gateway StatefulSet is missing expected pod labels")
        return {key: str(labels[key]) for key in selector_keys}
    raise InstallRenderError("rendered Gateway StatefulSet was not found for workspace policy")


@dataclass(frozen=True)
class RenderedWorkspace:
    chart: Path
    values: Path
    documents: tuple[Manifest, ...]


def render_workspace(
    *,
    chart: Path,
    output_dir: Path,
    release: str,
    namespace: str,
    gateway_namespace: str,
    gateway_service_account: str,
    sandbox_service_account: str,
    gateway_pod_selector: Mapping[str, str],
) -> RenderedWorkspace:
    """Render the namespace-scoped workspace RBAC and network policy."""
    values = {
        "gateway": {
            "serviceAccount": {
                "name": gateway_service_account,
                "namespace": gateway_namespace,
            },
            "networkPolicy": {"podSelector": dict(gateway_pod_selector)},
        },
        "sandboxServiceAccount": {
            "create": True,
            "name": sandbox_service_account,
        },
    }
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    values_path = output_dir / "workspace-values.yaml"
    values_path.write_text(yaml.safe_dump(values, sort_keys=True), encoding="utf-8")
    os.chmod(values_path, 0o600)
    try:
        rendered = _run(
            [
                "helm",
                "template",
                release,
                str(chart),
                "--namespace",
                namespace,
                "--values",
                str(values_path),
            ],
            timeout=180,
        )
    except AdminFoundationError as exc:
        raise InstallRenderError(
            f"Helm could not render workspace chart {chart.name}: {exc}"
        ) from exc

    documents: list[Manifest] = []
    try:
        rendered_documents = yaml.safe_load_all(rendered)
        for document in rendered_documents:
            if not isinstance(document, dict):
                continue
            if document.get("kind") == "Namespace":
                raise InstallRenderError("OpenShell workspace chart must not create namespaces")
            metadata = document.get("metadata")
            if not isinstance(metadata, dict) or not metadata.get("name"):
                raise InstallRenderError("workspace chart resource has incomplete metadata")
            if metadata.get("namespace") not in {None, namespace}:
                raise InstallRenderError(
                    "workspace chart rendered a resource outside the run namespace"
                )
            metadata["namespace"] = namespace
            documents.append(document)
    except yaml.YAMLError as exc:
        raise InstallRenderError("workspace chart rendered invalid YAML") from exc
    if not documents:
        raise InstallRenderError("OpenShell workspace chart rendered no resources")
    return RenderedWorkspace(chart=chart, values=values_path, documents=tuple(documents))
