#!/usr/bin/env python3
"""Install the DCH controller from the checked out source chart."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)

RUN_LABEL = "dch.openshift-psap.org/run-id"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
RELEASE = "dc-controller"
CRDS = (
    "dataconnectservices.dataconnecthub.opendatahub.io",
    "initdataconnections.dataconnecthub.opendatahub.io",
    "initdataconnectiontypes.dataconnecthub.opendatahub.io",
)
EXISTING_CLUSTER_ROLES = ("dch-admin", "dch-read", "dch-read-write")

try:
    from projects.core.dsl import entrypoint, execute_tasks, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False


def _oc_base(kubeconfig: str | None, target_context: str | None) -> list[str]:
    cmd = ["oc"]
    if kubeconfig:
        cmd += ["--kubeconfig", kubeconfig]
    if target_context:
        cmd += ["--context", target_context]
    return cmd


def _helm_base(kubeconfig: str | None, target_context: str | None) -> list[str]:
    cmd = ["helm"]
    if kubeconfig:
        cmd += ["--kubeconfig", kubeconfig]
    if target_context:
        cmd += ["--kube-context", target_context]
    return cmd


def _verify_api_server(oc: list[str], expected_api_server: str | None) -> None:
    if not expected_api_server or not expected_api_server.startswith("https://"):
        raise ValueError("expected_api_server is required and must use https://")
    result = subprocess.run(
        [*oc, "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    server = result.stdout.strip().strip("'\"")
    if result.returncode != 0 or not server:
        raise RuntimeError("could not resolve the selected cluster API server")
    if server != expected_api_server:
        raise RuntimeError("selected cluster API server does not match expected_api_server")


def _not_found(stderr: str) -> bool:
    value = stderr.lower()
    return (
        "not found" in value
        or "could not find the requested resource" in value
        or "no matches for kind" in value
        or "doesn't have a resource type" in value
    )


def _release_installed(helm: list[str], namespace: str) -> bool:
    result = subprocess.run(
        [*helm, "status", RELEASE, "--namespace", namespace, "--output", "json"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode == 0:
        try:
            status = json.loads(result.stdout).get("info", {}).get("status")
        except json.JSONDecodeError as exc:
            raise RuntimeError("could not read DCH Helm release status") from exc
        if status != "deployed":
            raise RuntimeError(f"existing DCH Helm release is not deployed (status={status})")
        return True
    if result.returncode == 127:
        raise RuntimeError("helm is not installed")
    if _not_found(result.stderr):
        return False
    raise RuntimeError("could not inspect the DCH Helm release")


def _resource_exists(oc: list[str], resource: str, name: str, namespace: str | None = None) -> bool:
    cmd = [*oc, "get", resource, name]
    if namespace:
        cmd += ["--namespace", namespace]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if result.returncode == 0:
        return True
    if _not_found(result.stderr):
        return False
    raise RuntimeError(f"could not inspect {resource}/{name}")


def _marker_name(owner_run_id: str) -> str:
    return f"dch-forge-controller-owner-{owner_run_id}"


def _read_owner_marker(oc: list[str], namespace: str, owner_run_id: str) -> dict | None:
    result = subprocess.run(
        [
            *oc,
            "get",
            "configmap",
            _marker_name(owner_run_id),
            "--namespace",
            namespace,
            "-o",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        if _not_found(result.stderr):
            return None
        raise RuntimeError("could not inspect DCH controller ownership marker")
    try:
        marker = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DCH controller ownership marker") from exc
    labels = marker.get("metadata", {}).get("labels", {})
    if labels.get(RUN_LABEL) != owner_run_id:
        raise RuntimeError("DCH controller ownership marker does not match this run")
    return marker


def _apply_owner_marker(
    oc: list[str], namespace: str, owner_run_id: str, owned_crds: list[str]
) -> None:
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": _marker_name(owner_run_id),
            "namespace": namespace,
            "labels": {MANAGED_BY_LABEL: "forge", RUN_LABEL: owner_run_id},
        },
        "data": {"release": RELEASE, "owned-crds": ",".join(owned_crds)},
    }
    result = subprocess.run(
        [*oc, "apply", "-f", "-"],
        input=json.dumps(manifest),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError("could not record DCH controller run ownership")


def _write_result(artifact_dir: pathlib.Path, payload: dict) -> None:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "controller-install.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _install_controller(
    *,
    kubeconfig: str | None,
    target_context: str | None,
    expected_api_server: str | None,
    source_dir: str,
    namespace: str,
    owner_run_id: str,
    artifact_dir: str | None,
    related_images: dict | None = None,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    helm = _helm_base(kubeconfig, target_context)
    _verify_api_server(oc, expected_api_server)
    art = pathlib.Path(artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts/controller"))
    art.mkdir(parents=True, exist_ok=True)
    chart = pathlib.Path(source_dir) / "dc-controller" / "charts"
    if not (chart / "Chart.yaml").is_file():
        raise FileNotFoundError(f"DCH Helm chart not found: {chart}")

    marker = _read_owner_marker(oc, namespace, owner_run_id)
    if _release_installed(helm, namespace):
        logger.info("Using existing deployed DCH controller release in %s", namespace)
        result = {
            "namespace": namespace,
            "release": RELEASE,
            "run_owned": marker is not None,
            "status": "DEPLOYED",
        }
        if marker is not None:
            result["owned_crds"] = marker.get("data", {}).get("owned-crds", "").split(",")
        _write_result(art, result)
        return True

    if _resource_exists(oc, "dataconnectservice", "default-dataconnectservice", namespace):
        raise RuntimeError(
            f"DCH resources already exist in {namespace} but no managed Helm release was found; refusing to take ownership"
        )
    for role in EXISTING_CLUSTER_ROLES:
        if _resource_exists(oc, "clusterrole", role):
            raise RuntimeError(
                f"clusterrole/{role} exists without a DCH Helm release; refusing to replace shared RBAC"
            )

    previously_owned_crds = (
        marker.get("data", {}).get("owned-crds", "").split(",") if marker else []
    )
    owned_crds = [
        name
        for name in CRDS
        if name in previously_owned_crds or not _resource_exists(oc, "crd", name)
    ]
    _apply_owner_marker(oc, namespace, owner_run_id, owned_crds)

    install_command = [*helm, "install", RELEASE, str(chart), "--namespace", namespace]
    service_ca_enabled = _resource_exists(oc, "configmap", "openshift-service-ca.crt", namespace)
    if service_ca_enabled:
        install_command += ["--set", "serviceCA.enabled=true"]
    controller_image = (related_images or {}).get("controllerManager")
    if controller_image:
        image_ref = str(controller_image)
        if "@" in image_ref:
            raise ValueError(
                "related_images.controllerManager must use a tag reference because the chart "
                "combines controllerManager.image.repository and controllerManager.image.tag"
            )
        last_colon = image_ref.rfind(":")
        if last_colon < image_ref.rfind("/"):
            raise ValueError(
                "related_images.controllerManager must include an image tag"
            )
        repository, tag = image_ref[:last_colon], image_ref[last_colon + 1 :]
        if not repository or not tag:
            raise ValueError("related_images.controllerManager is not a valid image reference")
        install_command += [
            "--set-string",
            f"controllerManager.image.repository={repository}",
            "--set-string",
            f"controllerManager.image.tag={tag}",
        ]
    for image_key in ("restService", "flightService", "kubeRbacProxy"):
        image = (related_images or {}).get(image_key)
        if image:
            install_command += ["--set-string", f"relatedImages.{image_key}={image}"]
    result = subprocess.run(
        install_command,
        capture_output=True,
        text=True,
        timeout=330,
    )
    (art / "helm-install.log").write_text(
        result.stdout + "\n---stderr---\n" + result.stderr, encoding="utf-8"
    )
    for crd in owned_crds:
        if not _resource_exists(oc, "crd", crd):
            continue
        labeled = subprocess.run(
            [*oc, "label", "crd", crd, f"{RUN_LABEL}={owner_run_id}", "--overwrite"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if labeled.returncode != 0:
            raise RuntimeError(f"could not mark newly installed CRD {crd} for run-scoped cleanup")

    if result.returncode != 0:
        logger.error("DCH controller install failed; see sanitized helm-install.log")
        _write_result(
            art,
            {
                "namespace": namespace,
                "release": RELEASE,
                "run_owned": True,
                "owned_crds": owned_crds,
                "service_ca_enabled": service_ca_enabled,
                "status": "FAILED",
            },
        )
        return False

    rollout = subprocess.run(
        [
            *oc,
            "rollout",
            "status",
            "deployment/dc-controller-manager",
            "--namespace",
            namespace,
            "--timeout=300s",
        ],
        capture_output=True,
        text=True,
        timeout=310,
    )
    (art / "controller-rollout.log").write_text(
        rollout.stdout + "\n---stderr---\n" + rollout.stderr, encoding="utf-8"
    )
    if rollout.returncode != 0:
        logger.error("DCH controller is not ready; see sanitized controller-rollout.log")
        _write_result(
            art,
            {
                "namespace": namespace,
                "release": RELEASE,
                "run_owned": True,
                "owned_crds": owned_crds,
                "service_ca_enabled": service_ca_enabled,
                "status": "FAILED",
            },
        )
        return False

    _write_result(
        art,
        {
            "namespace": namespace,
            "release": RELEASE,
            "run_owned": True,
            "owned_crds": owned_crds,
            "service_ca_enabled": service_ca_enabled,
            "status": "DEPLOYED",
        },
    )
    logger.info("Installed DCH controller and recorded run ownership in %s", namespace)
    return True


if HAS_DSL:

    @entrypoint
    def run(
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        source_dir: str,
        namespace: str = "opendatahub",
        owner_run_id: str,
        artifact_dir: str | None = None,
        related_images: dict | None = None,
    ):
        return execute_tasks(locals())

    @task
    def install_controller_task(args, _ctx):
        if not _install_controller(
            kubeconfig=args.kubeconfig,
            target_context=args.target_context,
            expected_api_server=args.expected_api_server,
            source_dir=args.source_dir,
            namespace=args.namespace,
            owner_run_id=args.owner_run_id,
            artifact_dir=args.artifact_dir,
            related_images=args.related_images,
        ):
            raise RuntimeError("DCH controller installation failed; see controller artifacts")

else:

    def run(
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        source_dir: str = "",
        namespace: str = "opendatahub",
        owner_run_id: str = "",
        artifact_dir: str | None = None,
        related_images: dict | None = None,
    ) -> bool:
        return _install_controller(
            kubeconfig=kubeconfig,
            target_context=target_context,
            expected_api_server=expected_api_server,
            source_dir=source_dir,
            namespace=namespace,
            owner_run_id=owner_run_id,
            artifact_dir=artifact_dir,
            related_images=related_images,
        )
