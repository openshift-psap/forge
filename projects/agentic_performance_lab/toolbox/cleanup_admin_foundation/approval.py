"""Validate the recorded admin-foundation install before cleanup operations."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal, TypedDict

import yaml

from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _run,
    _sha256,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    CLUSTER_SCOPED_KINDS,
    INSTALLATION_LABEL,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.plan import _review_digest
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    KIND_TO_API_RESOURCE,
    _verify_target,
    explicit_target,
)

CONTROLLER_CRD = "sandboxes.agents.x-k8s.io"
INSTALL_REPORT_SCHEMA = "aharush-tandem/admin-foundation/v1"


class DeletionResult(TypedDict):
    kind: str
    name: str
    namespace: str | None
    result: Literal["deleted", "already_absent"]


def require_approved_installation(
    *,
    kubeconfig: Path,
    target_context: str,
    expected_api_server: str,
    install_report: Path,
    review_sha256: str,
    namespaces: dict[str, str],
) -> tuple[list[str], dict[str, Any]]:
    """Load the successful deployment record and bind it to the explicit target."""
    oc = explicit_target(kubeconfig, target_context, expected_api_server)
    try:
        report = json.loads(install_report.read_text(encoding="utf-8"))
        target = report["target"]
        installation_id = report["installation_id"]
        recorded_namespaces = report.get("infrastructure_namespaces")
        source = report["source"]
        if (
            report.get("schema") != INSTALL_REPORT_SCHEMA
            or report.get("status")
            not in {
                "READY_ADMIN_FOUNDATION",
                "READY_BACKEND_SANDBOX",
                "INSTALLING",
                "NOT_READY",
            }
            or report.get("apply_requested") is not True
            or report.get("review_sha256") != review_sha256
        ):
            raise AdminFoundationError("cleanup requires the successful reviewed install report")
        if not isinstance(installation_id, str) or not installation_id.startswith(
            "aharush-tandem-"
        ):
            raise AdminFoundationError("install report has an invalid installation ID")
        if recorded_namespaces is None:
            recorded_namespaces = _legacy_namespaces(report)
            digest = _legacy_review_digest(report)
        else:
            digest = _review_digest(
                files=report["sha256"],
                pinned_assets=report["pinned_assets"],
                resource_names=report["resource_names"],
                target_server=target["api_server"],
                target_identity=target["identity"],
                target_context=target["context"],
                source_commit=source["git_commit"],
                installation_id=installation_id,
                infrastructure_namespaces=recorded_namespaces,
            )
        if (
            not isinstance(recorded_namespaces, dict)
            or not namespaces
            or any(
                role not in {"controller", "gateway", "run"}
                or recorded_namespaces.get(role) != name
                for role, name in namespaces.items()
            )
        ):
            raise AdminFoundationError("cleanup namespaces do not match the install report")
        if target["api_server"] != expected_api_server or target["context"] != target_context:
            raise AdminFoundationError("cleanup target does not match the install report")
        if digest != review_sha256:
            raise AdminFoundationError("install report changed after approval")
        _validate_resource_inventory(report, recorded_namespaces)
    except AdminFoundationError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError(
            "could not read a valid admin-foundation install report"
        ) from exc

    _, identity = _verify_target(
        oc=oc,
        expected_api_server=expected_api_server,
        namespaces=namespaces,
        installation_id=report["installation_id"],
    )
    if identity != report["target"]["identity"]:
        raise AdminFoundationError("cluster identity changed since the admin foundation install")
    return oc, report


def report_namespaces(install_report: Path) -> dict[str, str]:
    """Read and validate all Forge-owned namespaces from the install report."""
    try:
        report = json.loads(install_report.read_text(encoding="utf-8"))
        namespaces = report.get("infrastructure_namespaces")
        if namespaces is None:
            namespaces = _legacy_namespaces(report)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError(
            "could not read infrastructure namespaces from install report"
        ) from exc
    if (
        not isinstance(namespaces, dict)
        or set(namespaces) not in ({"controller", "gateway"}, {"controller", "gateway", "run"})
        or any(
            not isinstance(namespace, str) or not namespace.startswith("aharush-tandem-")
            for namespace in namespaces.values()
        )
    ):
        raise AdminFoundationError(
            "install report must identify the controller and Gateway namespaces"
        )
    return namespaces


def verify_install_report_inputs(report: dict[str, Any], inputs: dict[str, Path]) -> None:
    """Require cleanup inputs to be the original, hashed files from prepare."""
    try:
        for key, path in inputs.items():
            if path.resolve() != Path(report["diff_files"][key]).resolve():
                raise AdminFoundationError(f"wrong reviewed install input: {key}")
            if not path.is_file() or _sha256(path) != report["sha256"][key]:
                raise AdminFoundationError(f"reviewed install input changed: {key}")
    except (OSError, KeyError, TypeError) as exc:
        raise AdminFoundationError("could not validate reviewed install inputs") from exc


def _legacy_namespaces(report: dict[str, Any]) -> dict[str, str]:
    """Recover namespace names from pre-refactor reports that stored only object inventory."""
    installation_id = report.get("installation_id")
    resource_names = report.get("resource_names")
    if not isinstance(installation_id, str) or not installation_id.startswith("aharush-tandem-"):
        raise AdminFoundationError("legacy install report has an invalid installation ID")
    if not isinstance(resource_names, dict):
        raise AdminFoundationError("legacy install report has no resource inventory")
    controller_resources = resource_names.get("controller_install")
    cluster_resources = resource_names.get("cluster_scoped")
    if not isinstance(controller_resources, list) or not isinstance(cluster_resources, list):
        raise AdminFoundationError("legacy install report has an incomplete namespace inventory")
    controller_names = [
        item.get("name")
        for item in controller_resources
        if isinstance(item, dict) and item.get("kind") == "Namespace"
    ]
    if len(controller_names) != 1 or not isinstance(controller_names[0], str):
        raise AdminFoundationError("legacy install report must identify one controller namespace")
    controller_namespace = controller_names[0]
    gateway_names = [
        item.get("name")
        for item in cluster_resources
        if isinstance(item, dict)
        and item.get("kind") == "Namespace"
        and item.get("name") != controller_namespace
    ]
    if len(gateway_names) != 1 or not isinstance(gateway_names[0], str):
        raise AdminFoundationError("legacy install report must identify one Gateway namespace")
    return {"controller": controller_namespace, "gateway": gateway_names[0]}


def _legacy_review_digest(report: dict[str, Any]) -> str:
    """Verify the original v1 digest format emitted before namespace names were promoted."""
    try:
        target = report["target"]
        source = report["source"]
        payload = {
            "files": report["sha256"],
            "pinned_assets": report["pinned_assets"],
            "resource_names": report["resource_names"],
            "target": {
                "api_server": target["api_server"],
                "context": target["context"],
                "identity": target["identity"],
            },
            "source_commit": source["git_commit"],
        }
    except (KeyError, TypeError) as exc:
        raise AdminFoundationError("legacy install report is missing review-bound fields") from exc
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_resource_inventory(report: dict[str, Any], namespaces: dict[str, str]) -> None:
    """Require the exact resource names and namespace ownership recorded by prepare."""
    resource_names = report.get("resource_names")
    if not isinstance(resource_names, dict):
        raise AdminFoundationError("install report has no reviewed resource inventory")
    controller = resource_names.get("controller_install")
    cluster_scoped = resource_names.get("cluster_scoped")
    namespaced = resource_names.get("namespaced")
    if not all(isinstance(items, list) for items in (controller, cluster_scoped, namespaced)):
        raise AdminFoundationError("install report has an incomplete resource inventory")
    crds = [
        item
        for item in controller
        if isinstance(item, dict) and item.get("kind") == "CustomResourceDefinition"
    ]
    if len(crds) != 1 or crds[0].get("name") != CONTROLLER_CRD:
        raise AdminFoundationError("install report does not identify the shared Sandbox CRD")
    if not any(
        isinstance(item, dict)
        and item.get("kind") == "Deployment"
        and item.get("namespace") == namespaces["controller"]
        and item.get("name") == f"{report['installation_id']}-agent-sandbox-controller"
        for item in controller
    ):
        raise AdminFoundationError("install report has no expected controller Deployment")
    if not any(
        isinstance(item, dict)
        and item.get("kind") == "Namespace"
        and item.get("name") == namespaces["controller"]
        for item in controller
    ) or not any(
        isinstance(item, dict)
        and item.get("kind") == "Namespace"
        and item.get("name") == namespaces["gateway"]
        for item in cluster_scoped
    ):
        raise AdminFoundationError("install report has no expected infrastructure namespaces")
    if "run" in namespaces and not any(
        isinstance(item, dict)
        and item.get("kind") == "Namespace"
        and item.get("name") == namespaces["run"]
        for item in cluster_scoped
    ):
        raise AdminFoundationError("install report has no expected run namespace")
    for item in [*controller, *cluster_scoped, *namespaced]:
        if not isinstance(item, dict) or not item.get("kind") or not item.get("name"):
            raise AdminFoundationError("install report contains an invalid resource name")
        if item["kind"] == "Namespace":
            if item.get("name") not in namespaces.values():
                raise AdminFoundationError("install report contains an unexpected namespace")
        elif item.get("namespace"):
            if item["namespace"] not in namespaces.values():
                raise AdminFoundationError("install report contains an unexpected namespace")
    runtime_managed = resource_names.get("runtime_managed", [])
    if not isinstance(runtime_managed, list):
        raise AdminFoundationError("install report has an invalid runtime-managed inventory")
    for item in runtime_managed:
        if (
            not isinstance(item, dict)
            or item.get("kind") != "Secret"
            or not item.get("name")
            or item.get("namespace") not in namespaces.values()
        ):
            raise AdminFoundationError("install report has an invalid runtime-managed Secret")


def gateway_cluster_resources(report: dict[str, Any]) -> list[dict[str, str]]:
    """Select chart-owned cluster objects, excluding controller objects and shared CRDs."""
    inventory = report["resource_names"]
    controller_keys = {
        (item["kind"], item["name"], item.get("namespace", ""))
        for item in inventory["controller_install"]
    }
    return [
        item
        for item in inventory["cluster_scoped"]
        if item["kind"] not in {"Namespace", "CustomResourceDefinition"}
        and (item["kind"], item["name"], item.get("namespace", "")) not in controller_keys
    ]


def read_optional_resource(
    oc: list[str], *, kind: str, name: str, namespace: str | None = None
) -> dict[str, Any] | None:
    """Read one exact object, returning None only when it does not exist."""
    command = [*oc, "get", kind, name]
    if namespace:
        command.extend(("-n", namespace))
    command.extend(("-o", "json", "--ignore-not-found"))
    scope = f" in namespace {namespace}" if namespace else " at cluster scope"
    output = _run(command, timeout=60, operation=f"Read {kind}/{name}{scope}")
    if not output.strip():
        return None
    try:
        document = json.loads(output)
    except json.JSONDecodeError:
        raise AdminFoundationError(
            f"target returned invalid JSON for {kind}/{name}{scope}"
        ) from None
    if not isinstance(document, dict):
        raise AdminFoundationError(f"target returned an invalid object for {kind} {name}")
    return document


def require_installation_ownership(
    oc: list[str], *, kind: str, name: str, namespace: str | None, installation_id: str
) -> dict[str, Any] | None:
    """Reject an existing object unless the install report's ownership label matches."""
    document = read_optional_resource(oc, kind=kind, name=name, namespace=namespace)
    if document is None:
        return None
    labels = document.get("metadata", {}).get("labels") or {}
    if labels.get(INSTALLATION_LABEL) != installation_id:
        raise AdminFoundationError(f"refusing to remove unowned {kind} {name}")
    return document


def require_helm_release_ownership(
    oc: list[str],
    *,
    kind: str,
    name: str,
    namespace: str,
    release: str,
    release_namespace: str,
) -> dict[str, Any] | None:
    """Require the live object's Helm metadata to match the reviewed release."""
    document = read_optional_resource(oc, kind=kind, name=name, namespace=namespace)
    if document is None:
        return None
    metadata = document.get("metadata")
    labels = metadata.get("labels") if isinstance(metadata, dict) else None
    annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
    if (
        not isinstance(labels, dict)
        or labels.get("app.kubernetes.io/managed-by") != "Helm"
        or not isinstance(annotations, dict)
        or annotations.get("meta.helm.sh/release-name") != release
        or annotations.get("meta.helm.sh/release-namespace") != release_namespace
    ):
        raise AdminFoundationError(
            f"refusing to remove {kind} {name} outside Helm release {release}"
        )
    return document


def can_delete(oc: list[str], *, kind: str, namespace: str | None = None) -> None:
    """Fail before cleanup begins when the target identity cannot delete an object type."""
    resource = KIND_TO_API_RESOURCE.get(kind)
    if resource is None:
        raise AdminFoundationError(f"cleanup cannot safely map Kubernetes resource kind: {kind}")
    command = [*oc, "auth", "can-i", "delete", resource]
    if namespace:
        command.extend(("-n", namespace))
    scope = f" in namespace {namespace}" if namespace else " at cluster scope"
    if (
        _run(command, operation=f"Check permission to delete {resource}{scope}").strip().lower()
        != "yes"
    ):
        raise AdminFoundationError(f"target identity cannot delete {resource}{scope}")


def can_gateway_port_forward(oc: list[str], *, namespace: str) -> None:
    """Require the read and port-forward rights used by authenticated Gateway calls."""
    for verb, resource in (
        ("get", "services"),
        ("get", "pods"),
        ("list", "pods"),
        ("create", "pods/portforward"),
    ):
        command = [*oc, "auth", "can-i", verb, resource, "-n", namespace]
        if (
            _run(command, operation=f"Check permission for Gateway access in {namespace}")
            .strip()
            .lower()
            != "yes"
        ):
            raise AdminFoundationError(
                f"target identity lacks required permission: {verb} {resource} in namespace {namespace}"
            )


def can_read_gateway_auth_secrets(oc: list[str], *, namespace: str) -> None:
    """Require read access to Gateway TLS and test operator credentials."""
    command = [*oc, "auth", "can-i", "get", "secrets", "-n", namespace]
    if (
        _run(command, operation=f"Check Gateway Secret read permission in {namespace}")
        .strip()
        .lower()
        != "yes"
    ):
        raise AdminFoundationError(
            f"target identity lacks required permission: get secrets in namespace {namespace}"
        )


def delete_owned_resource(
    oc: list[str], *, kind: str, name: str, namespace: str | None, installation_id: str
) -> DeletionResult:
    """Delete a reviewed object after rechecking its ownership and confirm its absence."""
    result: DeletionResult = {
        "kind": kind,
        "name": name,
        "namespace": namespace,
        "result": "already_absent",
    }
    if (
        require_installation_ownership(
            oc, kind=kind, name=name, namespace=namespace, installation_id=installation_id
        )
        is None
    ):
        return result
    can_delete(oc, kind=kind, namespace=namespace)
    command = [*oc, "delete", kind, name]
    if namespace:
        command.extend(("-n", namespace))
    command.extend(("--ignore-not-found=true", "--wait=true", "--timeout=180s"))
    scope = f" in namespace {namespace}" if namespace else " at cluster scope"
    _run(command, timeout=240, operation=f"Delete {kind}/{name}{scope}")
    if read_optional_resource(oc, kind=kind, name=name, namespace=namespace) is not None:
        raise AdminFoundationError(f"{kind}/{name}{scope} still exists after deletion")
    result["result"] = "deleted"
    return result


def gateway_release_objects(
    *,
    kubeconfig: Path,
    target_context: str,
    namespace: str,
    release: str,
    allowed_namespaces: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return names from the exact Helm release manifest without exposing its contents."""
    release_namespaces = (
        frozenset((namespace,)) if allowed_namespaces is None else allowed_namespaces
    )
    if (
        not release_namespaces
        or namespace not in release_namespaces
        or any(not item for item in release_namespaces)
    ):
        raise AdminFoundationError("Helm release namespace allowlist is invalid")
    oc = ["oc", "--kubeconfig", str(kubeconfig), "--context", target_context]
    if read_optional_resource(oc, kind="namespace", name=namespace) is None:
        return []
    prefix = ["helm", "--kubeconfig", str(kubeconfig), "--kube-context", target_context]
    listed = _run(
        [
            *prefix,
            "list",
            "--all",
            "--filter",
            f"^{release}$",
            "--namespace",
            namespace,
            "--output",
            "json",
        ]
    )
    try:
        releases = json.loads(listed)
    except json.JSONDecodeError as exc:
        raise AdminFoundationError(
            "Helm returned invalid release inventory during cleanup"
        ) from exc
    if not isinstance(releases, list):
        raise AdminFoundationError("Helm returned an invalid release inventory during cleanup")
    matching = [item for item in releases if isinstance(item, dict) and item.get("name") == release]
    if len(matching) > 1:
        raise AdminFoundationError("Helm returned duplicate matching releases during cleanup")
    if not matching:
        return []
    manifest = _run([*prefix, "get", "manifest", release, "--namespace", namespace])
    objects: list[dict[str, Any]] = []
    try:
        for item in yaml.safe_load_all(manifest):
            if not isinstance(item, dict):
                continue
            metadata = item.get("metadata") or {}
            if not isinstance(metadata, dict) or not metadata.get("name"):
                raise AdminFoundationError("Helm release contains a resource with invalid metadata")
            if not isinstance(item.get("kind"), str) or not item["kind"]:
                raise AdminFoundationError("Helm release contains a resource with no kind")
            kind = item["kind"]
            if kind == "Namespace":
                raise AdminFoundationError(
                    "Helm release unexpectedly owns an infrastructure namespace"
                )
            if kind == "CustomResourceDefinition":
                raise AdminFoundationError(
                    "Helm release manifest contains a CRD; refusing to risk deleting shared API"
                )
            if kind not in CLUSTER_SCOPED_KINDS:
                item_namespace = metadata.get("namespace")
                if item_namespace not in release_namespaces:
                    raise AdminFoundationError("Helm release contains an unexpected namespace")
            objects.append(
                {
                    "kind": item.get("kind"),
                    "name": metadata["name"],
                    "namespace": metadata.get("namespace") or "",
                }
            )
    except yaml.YAMLError as exc:
        raise AdminFoundationError(
            "Helm returned invalid resource manifests during cleanup"
        ) from exc
    if not objects:
        raise AdminFoundationError("Helm release has an empty manifest; refusing ambiguous cleanup")
    return objects
