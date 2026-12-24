"""Write the foundation install inventory and safe review artifacts."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .assets import chart_tree_sha256
from .foundation import InstallRenderError, _sha256, _write_json
from .gateway import RenderedGateway
from .manifests import (
    CLUSTER_SCOPED_KINDS,
    DIGEST_IMAGE,
    Manifest,
    label_installation,
    write_manifests,
)
from .workspace import RenderedWorkspace


def _pod_template(document: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, int]:
    kind = document.get("kind")
    spec = document.get("spec")
    if not isinstance(spec, Mapping):
        return None, 0
    if kind == "CronJob":
        job_template = spec.get("jobTemplate")
        job_spec = job_template.get("spec") if isinstance(job_template, Mapping) else None
        pod_template = job_spec.get("template") if isinstance(job_spec, Mapping) else None
        pod_spec = pod_template.get("spec") if isinstance(pod_template, Mapping) else None
        return (pod_spec if isinstance(pod_spec, Mapping) else None), 1
    if kind in {
        "Deployment",
        "StatefulSet",
        "DaemonSet",
        "ReplicaSet",
        "ReplicationController",
        "Job",
    }:
        pod_template = spec.get("template")
        pod_spec = pod_template.get("spec") if isinstance(pod_template, Mapping) else None
        replicas = spec.get("replicas", 1)
        if kind == "Job":
            replicas = spec.get("parallelism", 1)
        return (pod_spec if isinstance(pod_spec, Mapping) else None), replicas if isinstance(
            replicas, int
        ) else 0
    if kind == "Pod":
        return spec, 1
    return None, 0


def _pod_resource_inventory(documents: list[dict[str, Any]]) -> dict[str, Any]:
    pods: list[dict[str, Any]] = []
    missing: list[str] = []
    unpinned_images: list[str] = []
    for document in documents:
        pod_spec, replicas = _pod_template(document)
        if pod_spec is None:
            continue
        metadata = document.get("metadata", {})
        namespace = str(metadata.get("namespace") or "")
        name = str(metadata.get("name") or "")
        containers: list[dict[str, Any]] = []
        for kind in ("initContainers", "containers", "ephemeralContainers"):
            values = pod_spec.get(kind, [])
            if not isinstance(values, list):
                missing.append(f"{namespace}/{name}: invalid {kind}")
                continue
            for container in values:
                if not isinstance(container, Mapping):
                    missing.append(f"{namespace}/{name}: invalid container in {kind}")
                    continue
                container_name = str(container.get("name") or "unnamed")
                image = str(container.get("image") or "")
                resources = container.get("resources", {})
                resources = resources if isinstance(resources, Mapping) else {}
                requests = resources.get("requests", {})
                limits = resources.get("limits", {})
                requests = requests if isinstance(requests, Mapping) else {}
                limits = limits if isinstance(limits, Mapping) else {}
                for boundary, values_by_name in (("requests", requests), ("limits", limits)):
                    for resource in ("cpu", "memory"):
                        if not values_by_name.get(resource):
                            missing.append(
                                f"{namespace}/{name}/{container_name}: missing {boundary}.{resource}"
                            )
                if not DIGEST_IMAGE.fullmatch(image):
                    unpinned_images.append(f"{namespace}/{name}/{container_name}={image}")
                containers.append(
                    {
                        "name": container_name,
                        "image": image,
                        "image_digest_pinned": bool(DIGEST_IMAGE.fullmatch(image)),
                        "requests": {key: requests.get(key) for key in ("cpu", "memory")},
                        "limits": {key: limits.get(key) for key in ("cpu", "memory")},
                        "kind": kind,
                    }
                )
        volumes = []
        for volume in pod_spec.get("volumes", []):
            if not isinstance(volume, Mapping):
                continue
            source = volume.get("persistentVolumeClaim")
            volumes.append(
                {
                    "name": volume.get("name"),
                    "pvc": source.get("claimName") if isinstance(source, Mapping) else None,
                    "empty_dir_size_limit": (volume.get("emptyDir") or {}).get("sizeLimit")
                    if isinstance(volume.get("emptyDir"), Mapping)
                    else None,
                }
            )
        pods.append(
            {
                "kind": document.get("kind"),
                "namespace": namespace,
                "name": name,
                "replicas": replicas,
                "containers": containers,
                "volumes": volumes,
                "placement": {
                    "node_selector": pod_spec.get("nodeSelector", {}),
                    "affinity": pod_spec.get("affinity", {}),
                    "tolerations": pod_spec.get("tolerations", []),
                },
            }
        )
    return {
        "complete": not missing and not unpinned_images,
        "pods": pods,
        "missing_requests_or_limits": missing,
        "unpinned_images": unpinned_images,
    }


def _group_resources(
    documents: list[Manifest], installation_id: str
) -> tuple[list[Manifest], list[Manifest], list[dict[str, str]]]:
    cluster_scoped: list[Manifest] = []
    namespaced: list[Manifest] = []
    secret_refs: list[dict[str, str]] = []
    for document in documents:
        kind = document.get("kind")
        metadata = document.get("metadata", {})
        if kind == "Secret":
            if (
                not isinstance(metadata, dict)
                or not metadata.get("name")
                or not metadata.get("namespace")
            ):
                raise InstallRenderError("rendered Helm Secret has incomplete metadata")
            secret_refs.append(
                {
                    "namespace": metadata["namespace"],
                    "name": metadata["name"],
                    "created_by": "pinned Helm release",
                }
            )
            continue
        label_installation(document, installation_id)
        if kind in CLUSTER_SCOPED_KINDS:
            cluster_scoped.append(document)
            continue
        if not document["metadata"].get("namespace"):
            raise InstallRenderError(f"rendered namespaced resource has no namespace: {kind}")
        namespaced.append(document)
    return cluster_scoped, namespaced, secret_refs


def write_install_inventory(
    *,
    output_dir: Path,
    installation_id: str,
    agent_sandbox_manifest: Path,
    gateway_chart: Path,
    gateway: RenderedGateway,
    workspace_chart: Path,
    workspace: RenderedWorkspace,
    run_namespace_manifest: Path,
    documents: list[Manifest],
    apply_requested: bool,
    gateway_client_config: dict[str, Any] | None = None,
    runtime_workloads: dict[str, Any] | None = None,
    runtime_managed_secrets: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    rendered_documents = [*documents, *workspace.documents]
    cluster_scoped, namespaced, secret_refs = _group_resources(rendered_documents, installation_id)
    cluster_path = output_dir / "cluster-scoped.yaml"
    namespaced_path = output_dir / "namespaced.yaml"
    gateway_client_config_path = output_dir / "gateway-client-config.json"
    runtime_workloads_path = output_dir / "runtime-workloads.json"
    write_manifests(cluster_path, cluster_scoped)
    write_manifests(namespaced_path, namespaced)
    _write_json(gateway_client_config_path, gateway_client_config)
    _write_json(runtime_workloads_path, runtime_workloads)
    reviewed_files = {
        "cluster_scoped": cluster_path,
        "namespaced": namespaced_path,
        "gateway_values": gateway.values,
        "gateway_operator_values": gateway.operator_values,
        "gateway_post_renderer": gateway.post_renderer,
        "workspace_values": workspace.values,
        "run_namespace": run_namespace_manifest,
        "openshell_workspace_chart": workspace_chart,
        "gateway_client_config": gateway_client_config_path,
        "runtime_workloads": runtime_workloads_path,
    }
    files = {
        **reviewed_files,
        "patched_gateway_chart": gateway.chart,
        "gateway_chart_patch_manifest": gateway.chart.parent / "forge-patch.json",
    }
    objects = [
        {"scope": "cluster", "kind": item.get("kind"), "name": item.get("metadata", {}).get("name")}
        for item in cluster_scoped
    ] + [
        {
            "scope": "namespace",
            "namespace": item["metadata"]["namespace"],
            "kind": item.get("kind"),
            "name": item["metadata"].get("name"),
        }
        for item in namespaced
    ]
    inventory = {
        "schema": "aharush-tandem/install-diff/v1",
        "installation_id": installation_id,
        "versions": {
            "agent_sandbox_manifest_sha256": _sha256(agent_sandbox_manifest),
            "gateway_chart_sha256": _sha256(gateway_chart),
            "patched_gateway_chart_sha256": chart_tree_sha256(gateway.chart),
            "workspace_chart_version": "0.1.8",
            "workspace_chart_sha256": _sha256(workspace_chart),
        },
        "files": {key: str(path) for key, path in files.items()},
        "sha256": {key: _sha256(path) for key, path in reviewed_files.items()},
        "counts": {
            "cluster_scoped": len(cluster_scoped),
            "namespaced": len(namespaced),
        },
        "objects": objects,
        "secrets_created_by_helm": secret_refs,
        "runtime_managed_secrets": runtime_managed_secrets or [],
        "pod_resource_inventory": _pod_resource_inventory(namespaced),
        "apply_requested": apply_requested,
        "gateway_client_config": gateway_client_config,
        "runtime_workloads": runtime_workloads,
    }
    if gateway_client_config is not None and runtime_workloads is not None:
        try:
            backend = runtime_workloads["backend_sandbox"]
            image = backend["image"]
            resources = backend["resources"]
            inventory["runtime_workload_inventory"] = {
                "backend_sandbox": {
                    "name": backend["name"],
                    "namespace": gateway_client_config["run_namespace"],
                    "image": image,
                    "image_digest_pinned": bool(DIGEST_IMAGE.fullmatch(image)),
                    "cpu": resources["cpu"],
                    "memory": resources["memory"],
                    "kubernetes_requests_match_limits": True,
                    "resource_source": "OpenShell SandboxTemplate.resources.limits",
                }
            }
        except (KeyError, TypeError) as exc:
            raise InstallRenderError("runtime workload inventory is incomplete") from exc
    _write_json(output_dir / "install-inventory.json", inventory)
    return inventory
