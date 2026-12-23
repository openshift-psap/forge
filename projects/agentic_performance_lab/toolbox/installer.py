"""Render pinned Agent Sandbox and OpenShell install manifests for review."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

INSTALLATION_LABEL = "forge.openshift.io/installation"
CLUSTER_SCOPED_KINDS = {
    "Namespace",
    "CustomResourceDefinition",
    "ClusterRole",
    "ClusterRoleBinding",
}
DIGEST_IMAGE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
CERTGEN_RESOURCES = {
    "requests": {"cpu": "100m", "memory": "128Mi"},
    "limits": {"cpu": "500m", "memory": "512Mi"},
}
PINNED_INSTALL_ASSETS = {
    "agent-sandbox-v1.0.2.yaml": {
        "url": "https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.2/sandbox.yaml",
        "sha256": "5daf76bba85ba656a8877c9bcce1c9598bd124a61875b59b4256095fdbf1fcdb",
    },
    "helm-chart-0.1.8.tgz": {
        "chart": "oci://ghcr.io/nvidia/openshell/helm-chart",
        "version": "0.1.8",
        "sha256": "271368019433b7e5c0668757cdd880302a044924eb37077aef82a95d814efd84",
    },
}


class InstallRenderError(RuntimeError):
    """Pinned installation inputs could not be rendered safely."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _prepare_patched_gateway_chart(chart: Path, output_dir: Path, installation_id: str) -> Path:
    """Apply a small, version-checked OpenShell chart patch for certgen resources."""
    patch_dir = output_dir / "patched-gateway-chart"
    chart_dir = patch_dir / "helm-chart"
    marker_path = patch_dir / "forge-patch.json"
    base_digest = _sha256(chart)
    if patch_dir.exists():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            actual_tree_digest = _tree_sha256(chart_dir)
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            raise InstallRenderError(
                "existing OpenShell chart patch directory is incomplete"
            ) from exc
        if (
            marker.get("base_chart_sha256") != base_digest
            or marker.get("installation_id") != installation_id
            or marker.get("patched_chart_sha256") != actual_tree_digest
        ):
            raise InstallRenderError("existing OpenShell chart patch does not match pinned inputs")
        return chart_dir

    chart_dir.mkdir(mode=0o700, parents=True)
    with tarfile.open(chart, "r:gz") as archive:
        for member in archive.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts or not member_path.parts:
                raise InstallRenderError("pinned OpenShell chart contains an unsafe archive path")
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise InstallRenderError(
                    "pinned OpenShell chart contains an unsupported archive entry"
                )
            destination = patch_dir / member_path
            if member.isdir():
                destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            source = archive.extractfile(member)
            if source is None:
                raise InstallRenderError("pinned OpenShell chart file could not be read")
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination.write_bytes(source.read())

    template_path = chart_dir / "templates" / "certgen.yaml"
    try:
        template = template_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise InstallRenderError("pinned OpenShell chart has no certgen template") from exc
    image_pull_policy = "          imagePullPolicy: {{ .Values.gateway.image.pullPolicy | default .Values.global.image.pullPolicy }}\n"
    resource_block = (
        image_pull_policy
        + "          resources:\n"
        + "            {{- toYaml .Values.pkiInitJob.resources | nindent 12 }}\n"
    )
    if template.count(image_pull_policy) != 2:
        raise InstallRenderError(
            "pinned OpenShell certgen template changed; resource patch needs review"
        )
    template = template.replace(image_pull_policy, resource_block)
    label_pattern = re.compile(
        r'(?P<indent>[ \t]*)\{\{- include "openshell\.labels" \. \| nindent (?P<nindent>\d+) \}\}'
    )
    template, label_count = label_pattern.subn(
        lambda match: (
            f"{match.group(0)}\n"
            f"{match.group('indent')}forge.openshift.io/installation: {{{{ .Values.installationId | quote }}}}"
        ),
        template,
    )
    if label_count < 3:
        raise InstallRenderError(
            "pinned OpenShell certgen ownership labels changed; patch needs review"
        )
    template_path.write_text(template, encoding="utf-8")
    patched_digest = _tree_sha256(chart_dir)
    marker = {
        "schema": "aharush-tandem/openshell-chart-patch/v1",
        "base_chart_sha256": base_digest,
        "installation_id": installation_id,
        "certgen_resources": CERTGEN_RESOURCES,
        "patched_chart_sha256": patched_digest,
    }
    marker_path.write_text(json.dumps(marker, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(marker_path, 0o600)
    return chart_dir


def _run_asset_command(arguments: list[str], *, timeout: int = 600) -> None:
    result = subprocess.run(arguments, check=False, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise InstallRenderError(f"pinned install asset fetch failed: {detail[:1200]}")


def fetch_pinned_install_assets(output_dir: Path) -> dict[str, Path]:
    """Fetch the reviewed release files and verify their immutable SHA-256 pins."""
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = {name: output_dir / name for name in PINNED_INSTALL_ASSETS}
    for name, details in PINNED_INSTALL_ASSETS.items():
        path = paths[name]
        if not path.is_file():
            if "url" in details:
                _run_asset_command(
                    [
                        "curl",
                        "--fail",
                        "--location",
                        "--silent",
                        "--show-error",
                        "--retry",
                        "3",
                        "--output",
                        str(path),
                        str(details["url"]),
                    ]
                )
            else:
                _run_asset_command(
                    [
                        "helm",
                        "pull",
                        str(details["chart"]),
                        "--version",
                        str(details["version"]),
                        "--destination",
                        str(output_dir),
                    ]
                )
        os.chmod(path, 0o600)
        actual = _sha256(path)
        if actual != details["sha256"]:
            raise InstallRenderError(
                f"pinned install asset checksum mismatch for {name}: expected "
                f"{details['sha256']}, got {actual}"
            )
    return paths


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
) -> list[dict[str, Any]]:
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
    documents: list[dict[str, Any]] = []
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
            labels = metadata.setdefault("labels", {})
            labels.update(
                {
                    "pod-security.kubernetes.io/enforce": "restricted",
                    "pod-security.kubernetes.io/audit": "restricted",
                    "pod-security.kubernetes.io/warn": "restricted",
                }
            )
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
        if kind != "CustomResourceDefinition":
            labels = metadata.setdefault("labels", {})
            if not isinstance(labels, dict):
                raise InstallRenderError("Agent Sandbox manifest labels must be a mapping")
            labels[INSTALLATION_LABEL] = installation_id
        documents.append(document)
    if not documents:
        raise InstallRenderError("pinned Agent Sandbox manifest was empty")
    crds = [item for item in documents if item.get("kind") == "CustomResourceDefinition"]
    if len(crds) != 1 or crds[0].get("metadata", {}).get("name") != "sandboxes.agents.x-k8s.io":
        raise InstallRenderError(
            "Agent Sandbox release must contain the expected global Sandbox CRD"
        )
    return documents


def _run_helm(
    chart: Path,
    *,
    release: str,
    namespace: str,
    values_path: Path,
    post_renderer: Path,
    disable_agent_sandbox_preflight: bool = False,
) -> list[dict[str, Any]]:
    command = [
        "helm",
        "template",
        release,
        str(chart),
        "--namespace",
        namespace,
        "--values",
        str(values_path),
        "--post-renderer",
        str(post_renderer),
    ]
    if disable_agent_sandbox_preflight:
        command.extend(("--set", "agentSandbox.preflight.enabled=false"))
    result = subprocess.run(
        command,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise InstallRenderError(
            f"Helm could not render pinned chart {chart.name}: {detail[:1200]}"
        )
    try:
        return [item for item in yaml.safe_load_all(result.stdout) if isinstance(item, dict)]
    except yaml.YAMLError as exc:
        raise InstallRenderError(f"Helm output for {chart.name} was invalid YAML") from exc


def _namespace(name: str, installation_id: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": name,
            "labels": {
                INSTALLATION_LABEL: installation_id,
                "pod-security.kubernetes.io/enforce": "restricted",
                "pod-security.kubernetes.io/audit": "restricted",
                "pod-security.kubernetes.io/warn": "restricted",
            },
        },
    }


def _set_release_namespace(documents: list[dict[str, Any]], namespace: str) -> None:
    """Restore the release namespace when a chart omits it from metadata."""
    for document in documents:
        kind = document.get("kind")
        if kind in CLUSTER_SCOPED_KINDS or kind == "Namespace":
            continue
        metadata = document.setdefault("metadata", {})
        if not isinstance(metadata, dict):
            raise InstallRenderError("rendered resource metadata must be a mapping")
        metadata.setdefault("namespace", namespace)


def _write_post_renderer(path: Path, installation_id: str, namespace: str) -> None:
    """Make reviewed Helm output match the labels and resource budgets to install."""
    source = f"""#!{sys.executable}
import sys
import yaml

installation_id = {installation_id!r}
certgen_resources = {CERTGEN_RESOURCES!r}
cluster_scoped_kinds = {sorted(CLUSTER_SCOPED_KINDS)!r}
default_namespace = {namespace!r}
documents = list(yaml.safe_load_all(sys.stdin.read()))
sandbox_reader_role = f"{{installation_id}}-gateway-sandbox-reader"
documents.extend(
    [
        {{
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {{"name": sandbox_reader_role}},
            "rules": [
                {{
                    "apiGroups": ["agents.x-k8s.io"],
                    "resources": ["sandboxes"],
                    "verbs": ["get", "list", "watch"],
                }}
            ],
        }},
        {{
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {{"name": sandbox_reader_role}},
            "subjects": [
                {{
                    "kind": "ServiceAccount",
                    "name": f"{{installation_id}}-gateway",
                    "namespace": default_namespace,
                }}
            ],
            "roleRef": {{
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "Role",
                "name": sandbox_reader_role,
            }},
        }},
    ]
)
for document in documents:
    if not isinstance(document, dict):
        continue
    kind = document.get("kind")
    metadata = document.setdefault("metadata", {{}})
    if kind not in cluster_scoped_kinds and kind != "Namespace":
        metadata.setdefault("namespace", default_namespace)
    if kind != "CustomResourceDefinition":
        metadata.setdefault("labels", {{}})[{INSTALLATION_LABEL!r}] = installation_id
    spec = document.get("spec") or {{}}
    if kind == "Job":
        pod = ((spec.get("template") or {{}}).get("spec") or {{}})
    elif kind in {{"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "ReplicationController"}}:
        pod = ((spec.get("template") or {{}}).get("spec") or {{}})
    elif kind == "Pod":
        pod = spec
    else:
        continue
    if kind == "StatefulSet" and metadata.get("name") == f"{{installation_id}}-os-openshell":
        pod["hostUsers"] = False
    for container_kind in ("initContainers", "containers", "ephemeralContainers"):
        for container in pod.get(container_kind, []):
            if container.get("name") == "certgen" and not container.get("resources"):
                container["resources"] = certgen_resources
sys.stdout.write("---\\n".join(yaml.safe_dump(item, sort_keys=False) for item in documents if item))
"""
    path.write_text(source, encoding="utf-8")
    os.chmod(path, 0o700)


def _helm_image_values(image: str) -> dict[str, str]:
    if "@sha256:" not in image:
        raise InstallRenderError("OpenShell chart images must be digest-pinned")
    repository, digest = image.rsplit("@", 1)
    registry, _, path = repository.partition("/")
    if not registry or not path or not digest.startswith("sha256:"):
        raise InstallRenderError("invalid digest-pinned OpenShell image reference")
    return {"registry": registry, "repository": path, "tag": "", "digest": digest}


def _add_installation_label(document: dict[str, Any], installation_id: str) -> None:
    if document.get("kind") == "CustomResourceDefinition":
        return
    metadata = document.setdefault("metadata", {})
    labels = metadata.setdefault("labels", {})
    if not isinstance(labels, dict):
        raise InstallRenderError("rendered resource labels must be a mapping")
    labels[INSTALLATION_LABEL] = installation_id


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


def _render_documents(
    *,
    agent_sandbox_manifest: Path,
    gateway_chart: Path,
    output_dir: Path,
    installation_id: str,
    run_namespace: str,
    gateway_namespace: str,
    controller_namespace: str,
    workspace_size: str,
    storage_class: str | None,
    gateway_requests: Mapping[str, str],
    gateway_limits: Mapping[str, str],
    gateway_auth: Mapping[str, Any],
    platform_images: Mapping[str, str],
    controller_resources: Mapping[str, Mapping[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, str]]]:
    if not installation_id.startswith("aharush-tandem-"):
        raise InstallRenderError("installation_id must use the aharush-tandem- prefix")
    for boundary in ("requests", "limits"):
        values = gateway_requests if boundary == "requests" else gateway_limits
        if not all(values.get(key) for key in ("cpu", "memory")):
            raise InstallRenderError(
                f"Gateway resources require {boundary}.cpu and {boundary}.memory"
            )
    if not all(
        name.startswith("aharush-tandem-")
        for name in (run_namespace, gateway_namespace, controller_namespace)
    ):
        raise InstallRenderError("all managed namespaces must use the aharush-tandem- prefix")
    for path in (agent_sandbox_manifest, gateway_chart):
        if not path.is_file():
            raise FileNotFoundError(f"required pinned install asset is missing: {path}")

    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    patched_gateway_chart = _prepare_patched_gateway_chart(
        gateway_chart, output_dir, installation_id
    )
    values_dir = output_dir / "values"
    values_dir.mkdir(mode=0o700, exist_ok=True)
    gateway_release = f"{installation_id}-os"
    auth_mode = gateway_auth.get("mode")
    if auth_mode not in {"oidc", "mtls"}:
        raise InstallRenderError("gateway auth mode must be oidc or mtls")
    try:
        controller_image = platform_images["agent_sandbox_controller"]
        gateway_image = _helm_image_values(platform_images["openshell_gateway"])
        supervisor_image = _helm_image_values(platform_images["openshell_supervisor"])
        sandbox_runtime_image = _helm_image_values(platform_images["openshell_sandbox_runtime"])
        default_sandbox_image = _helm_image_values(platform_images["openshell_default_sandbox"])
    except KeyError as exc:
        raise InstallRenderError(f"missing pinned platform image: {exc.args[0]}") from exc
    gateway_values: dict[str, Any] = {
        "installationId": installation_id,
        "rbac": {
            # The chart's cluster and namespaced RBAC are installed from the
            # reviewed manifests below so admin and namespace roles stay split.
            "create": False,
            "clusterScoped": {
                "create": False,
                "clusterRoleName": f"{installation_id}-node-reader",
                "clusterRoleBindingName": f"{installation_id}-node-reader",
            },
        },
        # Real Helm installs must verify the controller CRD.  Only offline
        # template rendering disables this check in _run_helm.
        "agentSandbox": {"preflight": {"enabled": True}},
        "serviceAccount": {"create": True, "name": f"{installation_id}-gateway"},
        "workspaceResources": {"enabled": False},
        "server": {
            # The first checkpoint creates only infrastructure namespaces. Point
            # Gateway at its own namespace until the workload namespace is provisioned.
            "sandboxNamespace": gateway_namespace,
            "dataStorageSize": "2Gi",
            "dataStorageClass": storage_class or "",
            "workspaceDefaultStorageSize": workspace_size,
            "drivers": {
                "kubernetes": {
                    "workspaceMode": "shared",
                    "allowDriverConfig": False,
                    "resourceAdmission": {"enabled": True},
                }
            },
            "tls": {"enableMtls": auth_mode == "mtls"},
        },
        "gatewayConfig": {
            "openshell.gateway": {
                "compute_driver": "kubernetes",
                "mtls_auth": {"operator_enabled": False},
            },
            "openshell.drivers.kubernetes": {"allow_driver_config": False},
        },
        "resources": {
            "requests": dict(gateway_requests),
            "limits": dict(gateway_limits),
        },
        "pkiInitJob": {"resources": CERTGEN_RESOURCES},
        "global": {"image": {"tag": ""}},
        "gateway": {"image": gateway_image},
        "supervisor": {"image": supervisor_image},
        "sandboxRuntime": {"image": sandbox_runtime_image},
        "sandbox": {"image": default_sandbox_image},
    }
    if auth_mode == "oidc":
        issuer = gateway_auth.get("issuer")
        client_id = gateway_auth.get("client_id")
        audience = gateway_auth.get("audience")
        if not all(isinstance(value, str) and value for value in (issuer, client_id, audience)):
            raise InstallRenderError(
                "OIDC gateway rendering requires issuer, client ID and audience"
            )
        gateway_values["server"]["tls"]["clientCaSecretName"] = ""
        gateway_values["gatewayConfig"]["openshell.gateway"]["oidc"] = {
            "issuer": issuer,
            "audience": audience,
            "roles_claim": "roles",
            "admin_role": "openshell-admin",
            "user_role": "openshell-user",
        }
    gateway_values_path = values_dir / "gateway-values.yaml"
    gateway_rbac_values = dict(gateway_values)
    gateway_rbac_values["rbac"] = {
        "create": True,
        "clusterScoped": {
            "create": True,
            "clusterRoleName": f"{installation_id}-node-reader",
            "clusterRoleBindingName": f"{installation_id}-node-reader",
        },
    }
    gateway_rbac_values_path = values_dir / "gateway-rbac-values.yaml"
    gateway_post_renderer = output_dir / "gateway-post-renderer.py"
    _write_post_renderer(gateway_post_renderer, installation_id, gateway_namespace)
    for path, values in (
        (gateway_values_path, gateway_values),
        (gateway_rbac_values_path, gateway_rbac_values),
    ):
        path.write_text(yaml.safe_dump(values, sort_keys=True), encoding="utf-8")
        os.chmod(path, 0o600)

    agent_documents = prefix_agent_sandbox_manifest(
        agent_sandbox_manifest.read_text(encoding="utf-8"),
        installation_id=installation_id,
        controller_namespace=controller_namespace,
        controller_image=controller_image,
        controller_resources=controller_resources,
    )
    gateway_documents = _run_helm(
        patched_gateway_chart,
        release=gateway_release,
        namespace=gateway_namespace,
        values_path=gateway_values_path,
        post_renderer=gateway_post_renderer,
        disable_agent_sandbox_preflight=True,
    )
    gateway_rbac_documents = _run_helm(
        patched_gateway_chart,
        release=gateway_release,
        namespace=gateway_namespace,
        values_path=gateway_rbac_values_path,
        post_renderer=gateway_post_renderer,
        disable_agent_sandbox_preflight=True,
    )
    gateway_rbac_documents = [
        item
        for item in gateway_rbac_documents
        if item.get("kind") in {"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"}
    ]
    _set_release_namespace(gateway_documents, gateway_namespace)
    owned = [
        _namespace(gateway_namespace, installation_id),
        *agent_documents,
        *gateway_rbac_documents,
        *gateway_documents,
    ]
    secret_refs: list[dict[str, str]] = []
    safe_owned: list[dict[str, Any]] = []
    for document in owned:
        if document.get("kind") == "Secret":
            metadata = document.get("metadata", {})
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
        _add_installation_label(document, installation_id)
        safe_owned.append(document)
    cluster_scoped = [
        document for document in safe_owned if document.get("kind") in CLUSTER_SCOPED_KINDS
    ]
    namespaced = [
        document for document in safe_owned if document.get("kind") not in CLUSTER_SCOPED_KINDS
    ]
    for document in namespaced:
        if document.get("kind") != "Namespace" and not document.get("metadata", {}).get(
            "namespace"
        ):
            raise InstallRenderError(
                f"rendered namespaced resource has no namespace: {document.get('kind')}/"
                f"{document.get('metadata', {}).get('name')}"
            )
    return cluster_scoped, namespaced, secret_refs


def _write_yaml(path: Path, documents: list[dict[str, Any]]) -> None:
    text = "---\n".join(yaml.safe_dump(document, sort_keys=False) for document in documents)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def render_install_diff(
    *,
    agent_sandbox_manifest: Path,
    gateway_chart: Path,
    output_dir: Path,
    installation_id: str,
    run_namespace: str,
    gateway_namespace: str,
    controller_namespace: str,
    workspace_size: str,
    storage_class: str | None,
    gateway_requests: Mapping[str, str],
    gateway_limits: Mapping[str, str],
    gateway_auth: Mapping[str, Any],
    platform_images: Mapping[str, str],
    controller_resources: Mapping[str, Mapping[str, str]],
    apply_requested: bool = False,
) -> dict[str, Any]:
    """Render only the Agent Sandbox and OpenShell Gateway install inventory."""
    cluster_scoped, namespaced, secret_refs = _render_documents(
        agent_sandbox_manifest=agent_sandbox_manifest,
        gateway_chart=gateway_chart,
        output_dir=output_dir,
        installation_id=installation_id,
        run_namespace=run_namespace,
        gateway_namespace=gateway_namespace,
        controller_namespace=controller_namespace,
        workspace_size=workspace_size,
        storage_class=storage_class,
        gateway_requests=gateway_requests,
        gateway_limits=gateway_limits,
        gateway_auth=gateway_auth,
        platform_images=platform_images,
        controller_resources=controller_resources,
    )
    cluster_path = output_dir / "cluster-scoped.yaml"
    namespace_path = output_dir / "namespaced.yaml"
    patched_gateway_chart = output_dir / "patched-gateway-chart" / "helm-chart"
    _write_yaml(cluster_path, cluster_scoped)
    _write_yaml(namespace_path, namespaced)
    objects = [
        {"scope": "cluster", "kind": item.get("kind"), "name": item.get("metadata", {}).get("name")}
        for item in cluster_scoped
    ] + [
        {
            "scope": "namespace",
            "namespace": item.get("metadata", {}).get("namespace"),
            "kind": item.get("kind"),
            "name": item.get("metadata", {}).get("name"),
        }
        for item in namespaced
    ]
    inventory = {
        "schema": "aharush-tandem/install-diff/v1",
        "installation_id": installation_id,
        "versions": {
            "agent_sandbox_manifest_sha256": hashlib.sha256(
                agent_sandbox_manifest.read_bytes()
            ).hexdigest(),
            "gateway_chart_sha256": hashlib.sha256(gateway_chart.read_bytes()).hexdigest(),
            "patched_gateway_chart_sha256": _tree_sha256(patched_gateway_chart),
        },
        "files": {
            "cluster_scoped": str(cluster_path),
            "namespaced": str(namespace_path),
            "gateway_values": str(output_dir / "values" / "gateway-values.yaml"),
            "gateway_rbac_values": str(output_dir / "values" / "gateway-rbac-values.yaml"),
            "gateway_post_renderer": str(output_dir / "gateway-post-renderer.py"),
            "patched_gateway_chart": str(patched_gateway_chart),
            "gateway_chart_patch_manifest": str(
                output_dir / "patched-gateway-chart" / "forge-patch.json"
            ),
        },
        "sha256": {
            "cluster_scoped": _sha256(cluster_path),
            "namespaced": _sha256(namespace_path),
            "gateway_values": _sha256(output_dir / "values" / "gateway-values.yaml"),
            "gateway_rbac_values": _sha256(output_dir / "values" / "gateway-rbac-values.yaml"),
            "gateway_post_renderer": _sha256(output_dir / "gateway-post-renderer.py"),
        },
        "counts": {
            "cluster_scoped": len(cluster_scoped),
            "namespaced": len(namespaced),
        },
        "objects": objects,
        "secrets_created_by_helm": secret_refs,
        "pod_resource_inventory": _pod_resource_inventory(namespaced),
        "apply_requested": apply_requested,
    }
    inventory_path = output_dir / "install-inventory.json"
    inventory_path.write_text(
        json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.chmod(inventory_path, 0o600)
    return inventory
