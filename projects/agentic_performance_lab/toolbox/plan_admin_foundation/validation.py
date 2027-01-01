"""Validate install configuration, target identity, and permissions."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    PROJECT_ROOT,
    AdminFoundationError,
    AdminInstallArguments,
    FoundationTarget,
    _oc_prefix,
    _read_json,
    _run,
    _source_revision,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    DIGEST_IMAGE,
    INSTALLATION_LABEL,
)

KIND_TO_API_RESOURCE = {
    "ClusterRole": "clusterroles.rbac.authorization.k8s.io",
    "ClusterRoleBinding": "clusterrolebindings.rbac.authorization.k8s.io",
    "ConfigMap": "configmaps",
    "CustomResourceDefinition": "customresourcedefinitions.apiextensions.k8s.io",
    "Deployment": "deployments.apps",
    "Endpoints": "endpoints",
    "HorizontalPodAutoscaler": "horizontalpodautoscalers.autoscaling",
    "Job": "jobs.batch",
    "Namespace": "namespaces",
    "NetworkPolicy": "networkpolicies.networking.k8s.io",
    "PersistentVolumeClaim": "persistentvolumeclaims",
    "Pod": "pods",
    "PodDisruptionBudget": "poddisruptionbudgets.policy",
    "Role": "roles.rbac.authorization.k8s.io",
    "RoleBinding": "rolebindings.rbac.authorization.k8s.io",
    "Secret": "secrets",
    "Service": "services",
    "ServiceAccount": "serviceaccounts",
    "StatefulSet": "statefulsets.apps",
}


RBAC_EXTRA_PERMISSIONS = {
    "Role": ("escalate", "roles.rbac.authorization.k8s.io"),
    "RoleBinding": ("bind", "roles.rbac.authorization.k8s.io"),
    "ClusterRole": ("escalate", "clusterroles.rbac.authorization.k8s.io"),
    "ClusterRoleBinding": ("bind", "clusterroles.rbac.authorization.k8s.io"),
}


LIST_WATCH_API_RESOURCES = {
    "customresourcedefinitions.apiextensions.k8s.io",
    "deployments.apps",
    "jobs.batch",
    "statefulsets.apps",
}

DNS_LABEL = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")
MAX_INSTALLATION_ID_LENGTH = 38
OPENSHELL_CPU_QUANTITY = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|[0-9]+m)$")
OPENSHELL_MEMORY_QUANTITY = re.compile(r"^[0-9]+(?:Ki|Mi|Gi|Ti|Pi|Ei|K|M|G|T|P|E)?$")


def explicit_target(kubeconfig: Path, context: str, expected_api_server: str) -> list[str]:
    """Build the command prefix only for an explicit, credential-free cluster target."""
    if not kubeconfig.is_absolute() or not context:
        raise AdminFoundationError("an absolute kubeconfig and explicit context are required")
    validate_api_server(expected_api_server)
    return _oc_prefix(kubeconfig, context)


def validate_api_server(value: str) -> None:
    """Reject malformed or credential-bearing API server URLs before logging them."""
    message = "expected API server must be a credential-free HTTPS URL"
    try:
        server = urlsplit(value)
        port = server.port
    except ValueError:
        raise AdminFoundationError(message) from None
    if (
        server.scheme != "https"
        or not server.hostname
        or port == 0
        or server.username is not None
        or "?" in value
        or "#" in value
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise AdminFoundationError(message)


def _verify_target(
    *,
    oc: list[str],
    expected_api_server: str,
    namespaces: dict[str, str],
    installation_id: str,
) -> tuple[str, str]:
    observed_server = _run(
        [
            *oc,
            "config",
            "view",
            "--minify",
            "-o",
            "jsonpath={.clusters[0].cluster.server}",
        ]
    ).strip()
    if observed_server != expected_api_server:
        raise AdminFoundationError("explicit target API server does not match the expected server")
    identity = _run([*oc, "whoami"]).strip()
    if not identity:
        raise AdminFoundationError("target identity could not be verified")

    for namespace in namespaces.values():
        result = subprocess.run(
            [*oc, "get", "namespace", namespace, "-o", "json", "--ignore-not-found"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            raise AdminFoundationError("namespace ownership preflight failed")
        if not result.stdout.strip():
            continue
        try:
            document = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise AdminFoundationError("namespace inventory returned invalid JSON") from exc
        labels = document.get("metadata", {}).get("labels") or {}
        if labels.get(INSTALLATION_LABEL) != installation_id:
            raise AdminFoundationError(
                f"refusing to reuse namespace not owned by this installation: {namespace}"
            )
    return observed_server, identity


def _verify_install_permissions(
    *,
    oc: list[str],
    resources: list[dict[str, str]],
    gateway_namespace: str,
    helm_release_namespaces: tuple[str, ...] | None = None,
) -> None:
    """Check rendered-resource and readiness permissions before applying anything."""
    requirements: set[tuple[str, str, str | None]] = set()
    managed_verbs = {"create", "get", "patch", "update"}
    for resource in resources:
        kind = resource.get("kind", "")
        api_resource = KIND_TO_API_RESOURCE.get(kind)
        if api_resource is None:
            raise AdminFoundationError(
                f"permission preflight does not recognize rendered resource kind: {kind or '<empty>'}"
            )
        namespace = resource.get("namespace") or None
        for verb in managed_verbs:
            requirements.add((verb, api_resource, namespace))
        if api_resource == "jobs.batch" or resource.get("helm_hook"):
            requirements.add(("delete", api_resource, namespace))
        if api_resource in LIST_WATCH_API_RESOURCES:
            requirements.update(
                {("list", api_resource, namespace), ("watch", api_resource, namespace)}
            )
        extra_permission = RBAC_EXTRA_PERMISSIONS.get(kind)
        if extra_permission:
            verb, rbac_resource = extra_permission
            rbac_namespace = namespace if kind in {"Role", "RoleBinding"} else None
            requirements.add((verb, rbac_resource, rbac_namespace))

    # Helm stores release history in Secrets in each release namespace. The installer
    # also reads StorageClasses, Gateway TLS Secrets, and the ready Endpoint.
    for namespace in helm_release_namespaces or (gateway_namespace,):
        requirements.update(
            (verb, "secrets", namespace)
            for verb in ("create", "delete", "get", "list", "patch", "update")
        )
    requirements.add(("list", "storageclasses.storage.k8s.io", None))
    requirements.add(("get", "secrets", gateway_namespace))
    requirements.add(("get", "endpoints", gateway_namespace))
    requirements.update(
        {
            ("get", "services", gateway_namespace),
            ("get", "pods", gateway_namespace),
            ("list", "pods", gateway_namespace),
            ("create", "pods/portforward", gateway_namespace),
        }
    )

    for verb, api_resource, namespace in sorted(
        requirements, key=lambda item: (item[2] or "", item[1], item[0])
    ):
        command = [*oc, "auth", "can-i", verb, api_resource]
        if namespace:
            command.extend(("-n", namespace))
        if _run(command).strip().lower() != "yes":
            scope = f" in namespace {namespace}" if namespace else " at cluster scope"
            raise AdminFoundationError(
                f"target identity lacks required permission: {verb} {api_resource}{scope}"
            )


def _resolve_storage_class(oc: list[str], configured: str) -> str | None:
    storage_classes = _read_json(oc, "get", "storageclass")
    items = storage_classes.get("items") or []
    names = {item.get("metadata", {}).get("name") for item in items}
    if configured != "auto":
        if configured not in names:
            raise AdminFoundationError(f"configured StorageClass is not present: {configured}")
        return configured
    defaults = [
        item.get("metadata", {}).get("name")
        for item in items
        if (item.get("metadata", {}).get("annotations") or {}).get(
            "storageclass.kubernetes.io/is-default-class"
        )
        == "true"
    ]
    if len(defaults) != 1 or not defaults[0]:
        raise AdminFoundationError("expected exactly one default StorageClass")
    return str(defaults[0])


def _load_configuration(configuration: dict[str, Any] | None) -> dict[str, Any]:
    if configuration is None:
        configuration = yaml.safe_load(
            (PROJECT_ROOT / "orchestration" / "config.yaml").read_text(encoding="utf-8")
        )
    if not isinstance(configuration, dict):
        raise AdminFoundationError("deployment configuration must be a mapping")
    return configuration


def validate_configuration(configuration: dict[str, Any] | None) -> dict[str, Any]:
    """Validate the safe, effective configuration used by this deployment step."""
    config = _load_configuration(configuration)
    if "gateway_auth" in config:
        raise AdminFoundationError(
            "gateway_auth is not configured for performance-test deployments; "
            "Forge provisions the temporary Gateway mTLS identity"
        )
    deployment = config.get("deployment")
    if not isinstance(deployment, dict):
        raise AdminFoundationError("deployment configuration must be a mapping")

    installation_id = deployment.get("id")
    namespaces = deployment.get("namespaces")
    if (
        not isinstance(installation_id, str)
        or not installation_id.startswith("aharush-tandem-")
        or len(installation_id) > MAX_INSTALLATION_ID_LENGTH
        or not DNS_LABEL.fullmatch(installation_id)
    ):
        raise AdminFoundationError("installation ID must use the aharush-tandem- prefix")
    if not isinstance(namespaces, dict) or set(namespaces) != {"run", "gateway", "controller"}:
        raise AdminFoundationError("deployment.namespaces must define run, gateway and controller")
    if any(
        not isinstance(name, str)
        or not name.startswith("aharush-tandem-")
        or len(name) > 63
        or not DNS_LABEL.fullmatch(name)
        for name in namespaces.values()
    ):
        raise AdminFoundationError(
            "all infrastructure namespaces must use the aharush-tandem- prefix"
        )
    if len(set(namespaces.values())) != len(namespaces):
        raise AdminFoundationError("controller, Gateway, and run namespaces must be distinct")

    storage_class = deployment.get("storage_class")
    if not isinstance(storage_class, str) or not storage_class:
        raise AdminFoundationError("deployment.storage_class must be a non-empty string")
    for key in (
        "cluster_scoped_install_authorized",
        "apply",
        "allow_auto_apply",
        "network_policy_enforcement_confirmed",
    ):
        if type(deployment.get(key)) is not bool:
            raise AdminFoundationError(f"deployment.{key} must be a boolean")
    image_names = {
        "agent_sandbox_controller",
        "openshell_gateway",
        "openshell_supervisor",
        "openshell_sandbox_runtime",
        "openshell_default_sandbox",
    }
    images = config.get("images")
    platform_images = images.get("platform") if isinstance(images, dict) else None
    if not isinstance(platform_images, dict) or set(platform_images) != image_names:
        raise AdminFoundationError("images.platform must define all five pinned platform images")
    if any(not isinstance(image, str) or not image for image in platform_images.values()):
        raise AdminFoundationError("images.platform values must be non-empty strings")

    resources = config.get("resources")
    if not isinstance(resources, dict):
        raise AdminFoundationError("resources configuration must be a mapping")
    for name in ("gateway", "agent_sandbox_controller"):
        limits = resources.get(name)
        if not isinstance(limits, dict):
            raise AdminFoundationError(f"resources.{name} must be a mapping")
        for boundary in ("requests", "limits"):
            values = limits.get(boundary)
            if not isinstance(values, dict) or any(
                not isinstance(values.get(key), str) or not values[key] for key in ("cpu", "memory")
            ):
                raise AdminFoundationError(
                    f"resources.{name}.{boundary} requires non-empty cpu and memory strings"
                )

    sandbox = config.get("sandbox")
    workspace = sandbox.get("workspace") if isinstance(sandbox, dict) else None
    if (
        not isinstance(workspace, dict)
        or not isinstance(workspace.get("size"), str)
        or not workspace["size"]
    ):
        raise AdminFoundationError("sandbox.workspace.size must be a non-empty string")
    if not isinstance(sandbox, dict):
        raise AdminFoundationError("sandbox configuration must be a mapping")
    workspace_chart_sha256 = sandbox.get("workspace_chart_sha256")
    if workspace_chart_sha256 is not None and (
        not isinstance(workspace_chart_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", workspace_chart_sha256)
    ):
        raise AdminFoundationError(
            "sandbox.workspace_chart_sha256 must be null or a 64-character lowercase SHA-256"
        )
    backend_image = sandbox.get("backend_image")
    if not isinstance(backend_image, str) or not DIGEST_IMAGE.fullmatch(backend_image):
        raise AdminFoundationError("sandbox.backend_image must be digest-pinned")
    backend = sandbox.get("backend")
    backend_resources = backend.get("resources") if isinstance(backend, dict) else None
    if not isinstance(backend_resources, dict) or set(backend_resources) != {"cpu", "memory"}:
        raise AdminFoundationError(
            "sandbox.backend.resources must define only the OpenShell cpu and memory values"
        )
    cpu = backend_resources.get("cpu")
    if not isinstance(cpu, str) or not OPENSHELL_CPU_QUANTITY.fullmatch(cpu):
        raise AdminFoundationError(
            "sandbox.backend.resources.cpu must be a positive OpenShell CPU quantity"
        )
    if cpu.endswith("m"):
        try:
            millicores = int(cpu[:-1])
        except ValueError:
            millicores = 0
        valid_cpu = 0 < millicores <= (1 << 64) - 1
    else:
        try:
            parsed_cpu = float(cpu)
        except ValueError:
            parsed_cpu = 0.0
        valid_cpu = parsed_cpu > 0 and parsed_cpu < float("inf")
    if not valid_cpu:
        raise AdminFoundationError(
            "sandbox.backend.resources.cpu is outside OpenShell's supported positive range"
        )

    memory = backend_resources.get("memory")
    if not isinstance(memory, str) or not OPENSHELL_MEMORY_QUANTITY.fullmatch(memory):
        raise AdminFoundationError(
            "sandbox.backend.resources.memory must be a positive OpenShell memory quantity"
        )
    memory_amount = re.match(r"^[0-9]+", memory)
    try:
        amount = int(memory_amount.group()) if memory_amount is not None else 0
    except ValueError:
        amount = 0
    if amount == 0:
        raise AdminFoundationError("sandbox.backend.resources.memory must be greater than zero")
    if amount > (1 << 128) - 1:
        raise AdminFoundationError(
            "sandbox.backend.resources.memory exceeds OpenShell's supported quantity range"
        )

    return config


def preflight_target(
    *, arguments: AdminInstallArguments, configuration: dict[str, Any] | None = None
) -> FoundationTarget:
    """Validate deployment settings and verify the explicit target identity."""
    config = validate_configuration(configuration)
    deployment = config["deployment"]
    installation_id = deployment["id"]
    namespaces = deployment["namespaces"]
    if arguments.apply and deployment.get("cluster_scoped_install_authorized") is not True:
        raise AdminFoundationError(
            "cluster-scoped foundation installation is not authorized in deployment config"
        )
    if arguments.apply and not deployment["network_policy_enforcement_confirmed"]:
        raise AdminFoundationError(
            "confirm that the target CNI enforces ingress and egress NetworkPolicy before apply"
        )

    source_commit, source_tree_clean = _source_revision()

    oc = explicit_target(arguments.kubeconfig, arguments.context, arguments.expected_api_server)
    helm = [
        "helm",
        "--kubeconfig",
        str(arguments.kubeconfig),
        "--kube-context",
        arguments.context,
    ]
    target_server, target_identity = _verify_target(
        oc=oc,
        expected_api_server=arguments.expected_api_server,
        namespaces={role: namespaces[role] for role in ("controller", "gateway", "run")},
        installation_id=installation_id,
    )
    storage_class = _resolve_storage_class(oc, deployment["storage_class"])
    return FoundationTarget(
        arguments=arguments,
        configuration=config,
        installation_id=installation_id,
        namespaces={name: str(value) for name, value in namespaces.items()},
        oc=oc,
        helm=helm,
        target_server=target_server,
        target_identity=target_identity,
        source_commit=source_commit,
        source_tree_clean=source_tree_clean,
        storage_class=storage_class,
    )
