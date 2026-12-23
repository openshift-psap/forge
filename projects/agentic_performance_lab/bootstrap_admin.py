#!/usr/bin/env python3
"""Install and verify only the Agent Sandbox and OpenShell foundation."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent
TOOLBOX_ROOT = PROJECT_ROOT / "toolbox"
sys.path.insert(0, str(TOOLBOX_ROOT))

# Load the focused installer module directly so this bootstrap can run on the
# designated administration host without importing FORGE's full Python stack.
_installer_spec = importlib.util.spec_from_file_location(
    "aharush_tandem_installer", TOOLBOX_ROOT / "installer.py"
)
if _installer_spec is None or _installer_spec.loader is None:
    raise RuntimeError("could not load the FORGE installation renderer")
installer = importlib.util.module_from_spec(_installer_spec)
_installer_spec.loader.exec_module(installer)


class AdminBootstrapError(RuntimeError):
    """The admin foundation could not be installed or verified."""


def _run(arguments: list[str], *, timeout: int = 600) -> str:
    """Run an explicit-target command without logging its output or secrets."""
    try:
        result = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdminBootstrapError(
            f"command could not complete ({Path(arguments[0]).name})"
        ) from exc
    if result.returncode:
        raise AdminBootstrapError(
            f"command failed ({Path(arguments[0]).name}, exit {result.returncode})"
        )
    return result.stdout


def _write_yaml(path: Path, documents: list[dict[str, Any]]) -> None:
    payload = "---\n".join(yaml.safe_dump(item, sort_keys=False) for item in documents)
    path.write_text(payload, encoding="utf-8")
    os.chmod(path, 0o600)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _oc_prefix(kubeconfig: Path, context: str) -> list[str]:
    return ["oc", "--kubeconfig", str(kubeconfig), "--context", context]


def _read_json(oc: list[str], *arguments: str) -> dict[str, Any]:
    output = _run([*oc, *arguments, "-o", "json"])
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise AdminBootstrapError("target returned invalid JSON during preflight") from exc
    if not isinstance(value, dict):
        raise AdminBootstrapError("target returned an unexpected JSON value")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
        raise AdminBootstrapError("explicit target API server does not match the expected server")
    identity = _run([*oc, "whoami"]).strip()
    if not identity:
        raise AdminBootstrapError("target identity could not be verified")

    permissions = (
        ("create", "customresourcedefinitions.apiextensions.k8s.io", None),
        ("create", "clusterroles.rbac.authorization.k8s.io", None),
        ("create", "clusterrolebindings.rbac.authorization.k8s.io", None),
        ("create", "namespaces", None),
        ("create", "deployments.apps", namespaces["controller"]),
        ("create", "statefulsets.apps", namespaces["gateway"]),
    )
    for verb, resource, namespace in permissions:
        command = [*oc, "auth", "can-i", verb, resource]
        if namespace:
            command.extend(("-n", namespace))
        if _run(command).strip().lower() != "yes":
            raise AdminBootstrapError(
                f"target identity lacks required permission: {verb} {resource}"
            )

    for namespace in namespaces.values():
        result = subprocess.run(
            [*oc, "get", "namespace", namespace, "-o", "json", "--ignore-not-found"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode:
            raise AdminBootstrapError("namespace ownership preflight failed")
        if not result.stdout.strip():
            continue
        try:
            document = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise AdminBootstrapError("namespace inventory returned invalid JSON") from exc
        labels = document.get("metadata", {}).get("labels") or {}
        if labels.get(installer.INSTALLATION_LABEL) != installation_id:
            raise AdminBootstrapError(
                f"refusing to reuse namespace not owned by this installation: {namespace}"
            )
    return observed_server, identity


def _resolve_storage_class(oc: list[str], configured: str) -> str | None:
    storage_classes = _read_json(oc, "get", "storageclass")
    items = storage_classes.get("items") or []
    names = {item.get("metadata", {}).get("name") for item in items}
    if configured != "auto":
        if configured not in names:
            raise AdminBootstrapError(f"configured StorageClass is not present: {configured}")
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
        raise AdminBootstrapError("expected exactly one default StorageClass")
    return str(defaults[0])


def _validate_tls_secret(secret_data: dict[str, Any]) -> bool:
    """Check that the Gateway CA, certificate and private key are valid PEM data."""
    try:
        ca_certificate = base64.b64decode(secret_data["ca.crt"], validate=True)
        tls_certificate = base64.b64decode(secret_data["tls.crt"], validate=True)
        private_key = base64.b64decode(secret_data["tls.key"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error):
        return False

    checks = (
        (["openssl", "x509", "-noout", "-checkend", "0"], ca_certificate),
        (["openssl", "x509", "-noout", "-checkend", "0"], tls_certificate),
        (["openssl", "pkey", "-noout", "-check"], private_key),
    )
    for command, payload in checks:
        try:
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                input=payload,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode:
            return False
    return True


def _make_namespace(name: str, installation_id: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": name,
            "labels": {
                installer.INSTALLATION_LABEL: installation_id,
                "pod-security.kubernetes.io/enforce": "restricted",
                "pod-security.kubernetes.io/audit": "restricted",
                "pod-security.kubernetes.io/warn": "restricted",
            },
        },
    }


def _resource_names(path: Path) -> list[dict[str, str]]:
    names = []
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not isinstance(document, dict):
            continue
        metadata = document.get("metadata") or {}
        names.append(
            {
                "kind": str(document.get("kind") or ""),
                "namespace": str(metadata.get("namespace") or ""),
                "name": str(metadata.get("name") or ""),
            }
        )
    return names


def _apply_foundation(
    *,
    oc: list[str],
    helm: list[str],
    output_dir: Path,
    install_inventory: dict[str, Any],
    installation_id: str,
    controller_namespace: str,
    gateway_namespace: str,
) -> dict[str, Any]:
    files = install_inventory["files"]
    release = f"{installation_id}-os"
    controller_name = f"{installation_id}-agent-sandbox-controller"

    _run([*oc, "apply", "-f", str(output_dir / "controller-install.yaml")])
    _run(
        [
            *oc,
            "wait",
            "--for=condition=Established",
            "crd/sandboxes.agents.x-k8s.io",
            "--timeout=180s",
        ],
        timeout=240,
    )
    _run(
        [
            *oc,
            "rollout",
            "status",
            f"deployment/{controller_name}",
            "-n",
            controller_namespace,
            "--timeout=300s",
        ],
        timeout=360,
    )

    _run([*oc, "apply", "-f", str(output_dir / "foundation-namespaces.yaml")])
    _run(
        [
            *helm,
            "upgrade",
            "--install",
            release,
            files["patched_gateway_chart"],
            "--namespace",
            gateway_namespace,
            "--values",
            files["gateway_rbac_values"],
            "--post-renderer",
            files["gateway_post_renderer"],
            "--wait",
            "--timeout",
            "10m",
        ],
        timeout=720,
    )

    gateway_statefulset = f"{release}-openshell"
    gateway_service = gateway_statefulset
    _run(
        [
            *oc,
            "rollout",
            "status",
            f"statefulset/{gateway_statefulset}",
            "-n",
            gateway_namespace,
            "--timeout=600s",
        ],
        timeout=660,
    )

    controller = _read_json(
        oc,
        "get",
        "deployment",
        controller_name,
        "-n",
        controller_namespace,
    )
    crd = _read_json(oc, "get", "crd", "sandboxes.agents.x-k8s.io")
    gateway = _read_json(oc, "get", "statefulset", gateway_statefulset, "-n", gateway_namespace)
    service = _read_json(oc, "get", "endpoints", gateway_service, "-n", gateway_namespace)
    secret_inventory = _read_json(oc, "get", "secrets", "-n", gateway_namespace)
    expected_tls_secrets = {"openshell-client-tls", "openshell-server-tls"}
    tls_secrets = []
    for secret in secret_inventory.get("items") or []:
        secret_name = (secret.get("metadata") or {}).get("name")
        secret_data = secret.get("data") or {}
        if secret_name not in expected_tls_secrets:
            continue
        if not _validate_tls_secret(secret_data):
            raise AdminBootstrapError(
                f"OpenShell Gateway TLS Secret failed certificate validation: {secret_name}"
            )
        tls_secrets.append(secret_name)
    endpoint_addresses = [
        address.get("ip")
        for subset in service.get("subsets") or []
        for address in subset.get("addresses") or []
        if address.get("ip")
    ]
    established = any(
        condition.get("type") == "Established" and condition.get("status") == "True"
        for condition in crd.get("status", {}).get("conditions", [])
    )
    controller_ready = int(controller.get("status", {}).get("readyReplicas") or 0)
    gateway_ready = int(gateway.get("status", {}).get("readyReplicas") or 0)
    if not established or controller_ready < 1 or gateway_ready < 1:
        raise AdminBootstrapError("post-install readiness check failed")
    if not endpoint_addresses:
        raise AdminBootstrapError("OpenShell Gateway Service has no ready endpoints")
    if set(tls_secrets) != expected_tls_secrets:
        missing = sorted(expected_tls_secrets - set(tls_secrets))
        raise AdminBootstrapError(
            "OpenShell Gateway did not generate all expected TLS certificate Secrets: "
            + ", ".join(missing)
        )

    return {
        "controller": {
            "namespace": controller_namespace,
            "deployment": controller_name,
            "ready_replicas": controller_ready,
            "crd_established": established,
        },
        "gateway": {
            "namespace": gateway_namespace,
            "statefulset": gateway_statefulset,
            "ready_replicas": gateway_ready,
            "service": gateway_service,
            "ready_endpoints": len(endpoint_addresses),
            "tls_certificate_secret_names": sorted(tls_secrets),
        },
        "infrastructure_namespaces": [controller_namespace, gateway_namespace],
        "authentication": "deferred to the next checkpoint",
        "agent_and_backend_workloads": "not deployed",
    }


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
        raise AdminBootstrapError(
            "--apply requires --review-sha256 from a prior REVIEW_READY report"
        )
    if provided_sha256 and provided_sha256 != rendered_sha256:
        raise AdminBootstrapError("rendered install diff changed after review")


def bootstrap(
    *,
    arguments: argparse.Namespace,
    configuration: dict[str, Any] | None = None,
    allow_auto_apply: bool = False,
) -> dict[str, Any]:
    if configuration is None:
        configuration = yaml.safe_load(
            (PROJECT_ROOT / "orchestration" / "config.yaml").read_text(encoding="utf-8")
        )
    if not isinstance(configuration, dict):
        raise AdminBootstrapError("deployment configuration must be a mapping")
    config = configuration
    deployment = config["deployment"]
    installation_id = deployment["id"]
    namespaces = deployment["namespaces"]
    if not installation_id.startswith("aharush-tandem-"):
        raise AdminBootstrapError("installation ID must use the aharush-tandem- prefix")
    if any(not name.startswith("aharush-tandem-") for name in namespaces.values()):
        raise AdminBootstrapError(
            "all infrastructure namespaces must use the aharush-tandem- prefix"
        )
    if arguments.apply and deployment.get("cluster_scoped_install_authorized") is not True:
        raise AdminBootstrapError(
            "cluster-scoped foundation installation is not authorized in deployment config"
        )

    oc = _oc_prefix(arguments.kubeconfig, arguments.context)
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
        namespaces={"controller": namespaces["controller"], "gateway": namespaces["gateway"]},
        installation_id=installation_id,
    )
    storage_class = _resolve_storage_class(oc, deployment["storage_class"])

    assets = installer.fetch_pinned_install_assets(arguments.assets_dir)
    controller_resources = config["resources"]["agent_sandbox_controller"]
    controller_documents = installer.prefix_agent_sandbox_manifest(
        assets["agent-sandbox-v1.0.2.yaml"].read_text(encoding="utf-8"),
        installation_id=installation_id,
        controller_namespace=namespaces["controller"],
        controller_image=config["images"]["platform"]["agent_sandbox_controller"],
        controller_resources=controller_resources,
    )
    output_dir = arguments.output_dir
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    controller_path = output_dir / "controller-install.yaml"
    _write_yaml(controller_path, controller_documents)
    namespace_path = output_dir / "foundation-namespaces.yaml"
    _write_yaml(
        namespace_path,
        [
            _make_namespace(namespaces["gateway"], installation_id),
        ],
    )
    install_inventory = installer.render_install_diff(
        agent_sandbox_manifest=assets["agent-sandbox-v1.0.2.yaml"],
        gateway_chart=assets["helm-chart-0.1.8.tgz"],
        output_dir=output_dir / "rendered-install-diff",
        installation_id=installation_id,
        run_namespace=namespaces["run"],
        gateway_namespace=namespaces["gateway"],
        controller_namespace=namespaces["controller"],
        workspace_size=config["sandbox"]["workspace"]["size"],
        storage_class=storage_class,
        gateway_requests=config["resources"]["gateway"]["requests"],
        gateway_limits=config["resources"]["gateway"]["limits"],
        gateway_auth=config["gateway_auth"],
        platform_images=config["images"]["platform"],
        controller_resources=controller_resources,
    )
    diff_files = {
        "controller_install": str(controller_path),
        "foundation_namespaces": str(namespace_path),
        **install_inventory["files"],
    }
    diff_digests = {
        key: _sha256(Path(path)) for key, path in diff_files.items() if Path(path).is_file()
    }
    review_payload = {
        "files": diff_digests,
        "pinned_assets": install_inventory["versions"],
        "resource_names": {
            "controller_install": _resource_names(controller_path),
            "cluster_scoped": _resource_names(Path(install_inventory["files"]["cluster_scoped"])),
            "namespaced": _resource_names(Path(install_inventory["files"]["namespaced"])),
        },
    }
    review_sha256 = hashlib.sha256(
        json.dumps(review_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    _verify_apply_review(
        apply=arguments.apply,
        provided_sha256=arguments.review_sha256,
        rendered_sha256=review_sha256,
        allow_auto_apply=allow_auto_apply,
    )
    names = {
        "controller_install": _resource_names(controller_path),
        "cluster_scoped": _resource_names(Path(install_inventory["files"]["cluster_scoped"])),
        "namespaced": _resource_names(Path(install_inventory["files"]["namespaced"])),
    }
    report: dict[str, Any] = {
        "schema": "aharush-tandem/admin-foundation/v1",
        "status": "REVIEW_READY",
        "installation_id": installation_id,
        "target": {"api_server": target_server, "identity": target_identity},
        "resolved_storage_class": storage_class,
        "pinned_assets": install_inventory["versions"],
        "resource_names": names,
        "diff_files": diff_files,
        "sha256": diff_digests,
        "review_sha256": review_sha256,
        "apply_requested": arguments.apply,
    }
    _write_json(output_dir / "admin-foundation-review.json", report)
    if not arguments.apply:
        return report

    report["status"] = "INSTALLING"
    _write_json(output_dir / "admin-foundation-readiness.json", report)
    readiness = _apply_foundation(
        oc=oc,
        helm=helm,
        output_dir=output_dir,
        install_inventory=install_inventory,
        installation_id=installation_id,
        controller_namespace=namespaces["controller"],
        gateway_namespace=namespaces["gateway"],
    )
    report.update({"status": "READY_ADMIN_FOUNDATION", "readiness": readiness})
    _write_json(output_dir / "admin-foundation-readiness.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Install and verify Agent Sandbox plus OpenShell only."
    )
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--context", required=True)
    parser.add_argument("--expected-api-server", required=True)
    parser.add_argument(
        "--assets-dir",
        type=Path,
        default=Path("/tmp/aharush-tandem-admin/install-inputs"),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("/tmp/aharush-tandem-admin/artifacts"),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the reviewed controller, Gateway, and infrastructure namespace manifests",
    )
    parser.add_argument(
        "--review-sha256",
        help="review hash printed by a prior run; required together with --apply",
    )
    arguments = parser.parse_args()
    try:
        report = bootstrap(arguments=arguments)
    except (AdminBootstrapError, installer.InstallRenderError) as exc:
        print(f"Admin foundation failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    if arguments.apply and report["status"] != "READY_ADMIN_FOUNDATION":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
