"""Build and serialize the foundation Kubernetes manifests."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from .foundation import InstallRenderError

Manifest = dict[str, Any]

INSTALLATION_LABEL = "forge.openshift.io/installation"
CLUSTER_SCOPED_KINDS = {
    "Namespace",
    "CustomResourceDefinition",
    "ClusterRole",
    "ClusterRoleBinding",
}
DIGEST_IMAGE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")

RESTRICTED_NAMESPACE_LABELS = {
    "pod-security.kubernetes.io/enforce": "restricted",
    "pod-security.kubernetes.io/audit": "restricted",
    "pod-security.kubernetes.io/warn": "restricted",
}


def namespace_manifest(name: str, installation_id: str) -> Manifest:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": name,
            "labels": {
                INSTALLATION_LABEL: installation_id,
                **RESTRICTED_NAMESPACE_LABELS,
            },
        },
    }


def write_manifests(path: Path, documents: list[Manifest]) -> None:
    if any(document.get("kind") == "Secret" for document in documents):
        raise InstallRenderError("cannot write Secret objects to review artifacts")
    payload = "---\n".join(yaml.safe_dump(document, sort_keys=False) for document in documents)
    path.write_text(payload, encoding="utf-8")
    os.chmod(path, 0o600)


def label_installation(document: Manifest, installation_id: str) -> None:
    if document.get("kind") == "CustomResourceDefinition":
        return
    metadata = document.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise InstallRenderError("rendered resource metadata must be a mapping")
    labels = metadata.setdefault("labels", {})
    if not isinstance(labels, dict):
        raise InstallRenderError("rendered resource labels must be a mapping")
    labels[INSTALLATION_LABEL] = installation_id


def _replace_strings(value: Any, replacements: Mapping[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: _replace_strings(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_strings(item, replacements) for item in value]
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
    return value


def prefix_agent_sandbox_manifest(
    manifest_text: str,
    *,
    installation_id: str,
    controller_namespace: str,
    controller_image: str,
    controller_resources: Mapping[str, Mapping[str, str]],
) -> list[Manifest]:
    """Rename every release-owned object; retain the upstream global CRD name."""
    if not DIGEST_IMAGE.fullmatch(controller_image):
        raise InstallRenderError("Agent Sandbox controller image must be digest-pinned")
    for boundary in ("requests", "limits"):
        values = controller_resources.get(boundary)
        if not isinstance(values, Mapping) or not all(values.get(key) for key in ("cpu", "memory")):
            raise InstallRenderError(
                f"Agent Sandbox controller resources require {boundary}.cpu and {boundary}.memory"
            )
    replacements = {
        "agent-sandbox-system": controller_namespace,
        "agent-sandbox-controller": f"{installation_id}-agent-sandbox-controller",
    }
    documents: list[Manifest] = []
    for raw in yaml.safe_load_all(manifest_text):
        if not isinstance(raw, dict):
            continue
        document = _replace_strings(raw, replacements)
        metadata = document.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise InstallRenderError("Agent Sandbox manifest metadata must be a mapping")
        kind = document.get("kind")
        if kind == "Namespace":
            metadata["name"] = controller_namespace
            metadata.setdefault("labels", {}).update(RESTRICTED_NAMESPACE_LABELS)
        if (
            kind == "Deployment"
            and metadata.get("name") == f"{installation_id}-agent-sandbox-controller"
        ):
            pod_spec = document.get("spec", {}).get("template", {}).get("spec", {})
            containers = pod_spec.get("containers")
            init_containers = pod_spec.get("initContainers", [])
            if not isinstance(containers, list) or len(containers) != 1 or init_containers:
                raise InstallRenderError(
                    "pinned Agent Sandbox controller pod layout changed; resource budgets must be reviewed"
                )
            containers[0]["image"] = controller_image
            containers[0]["resources"] = {
                "requests": dict(controller_resources["requests"]),
                "limits": dict(controller_resources["limits"]),
            }
        label_installation(document, installation_id)
        documents.append(document)
    if not documents:
        raise InstallRenderError("pinned Agent Sandbox manifest was empty")
    crds = [item for item in documents if item.get("kind") == "CustomResourceDefinition"]
    if len(crds) != 1 or crds[0].get("metadata", {}).get("name") != "sandboxes.agents.x-k8s.io":
        raise InstallRenderError(
            "Agent Sandbox release must contain the expected global Sandbox CRD"
        )
    return documents
