#!/usr/bin/env python3
"""Uninstall only the DCH controller installed by the current run."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)

RUN_LABEL = "dch.openshift-psap.org/run-id"
RELEASE = "dc-controller"
CRDS = (
    "dataconnectservices.dataconnecthub.opendatahub.io",
    "initdataconnections.dataconnecthub.opendatahub.io",
    "initdataconnectiontypes.dataconnecthub.opendatahub.io",
)
CUSTOM_RESOURCES = ("dataconnectservices", "initdataconnections", "initdataconnectiontypes")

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


def _marker_name(owner_run_id: str) -> str:
    return f"dch-forge-controller-owner-{owner_run_id}"


def _read_marker(oc: list[str], namespace: str, owner_run_id: str) -> dict | None:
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
        if "not found" in result.stderr.lower():
            return None
        raise RuntimeError("could not inspect DCH controller ownership marker")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DCH controller ownership marker") from exc


def _custom_resources_empty(oc: list[str]) -> bool:
    for resource in CUSTOM_RESOURCES:
        result = subprocess.run(
            [*oc, "get", resource, "--all-namespaces", "-o", "json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            error = result.stderr.lower()
            if (
                "not found" in error
                or "could not find the requested resource" in error
                or "doesn't have a resource type" in error
            ):
                continue
            raise RuntimeError(f"could not inspect remaining DCH {resource}")
        try:
            items = json.loads(result.stdout).get("items", [])
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"could not parse remaining DCH {resource}") from exc
        if items:
            logger.error(
                "Preserving DCH controller because %d %s resource(s) remain", len(items), resource
            )
            return False
    return True


def _write_result(artifact_dir: pathlib.Path, payload: dict) -> None:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "controller-cleanup.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _uninstall_controller(
    *,
    kubeconfig: str | None,
    target_context: str | None,
    expected_api_server: str | None,
    namespace: str,
    owner_run_id: str,
    artifact_dir: str | None,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    helm = _helm_base(kubeconfig, target_context)
    _verify_api_server(oc, expected_api_server)
    art = pathlib.Path(
        artifact_dir or os.environ.get("ARTIFACT_DIR", "forge-artifacts/controller-cleanup")
    )
    art.mkdir(parents=True, exist_ok=True)
    marker = _read_marker(oc, namespace, owner_run_id)
    if marker is None:
        _write_result(art, {"namespace": namespace, "release": RELEASE, "run_owned": False})
        logger.info("No controller ownership marker for this run; preserving existing controller")
        return True

    labels = marker.get("metadata", {}).get("labels", {})
    if labels.get(RUN_LABEL) != owner_run_id:
        raise RuntimeError("DCH controller ownership marker does not match this run")
    if not _custom_resources_empty(oc):
        _write_result(
            art,
            {
                "namespace": namespace,
                "release": RELEASE,
                "run_owned": True,
                "status": "PRESERVED_IN_USE",
            },
        )
        return False

    uninstalled = subprocess.run(
        [
            *helm,
            "uninstall",
            RELEASE,
            "--namespace",
            namespace,
            "--wait",
            "--timeout",
            "5m",
        ],
        capture_output=True,
        text=True,
        timeout=330,
    )
    (art / "helm-uninstall.log").write_text(
        uninstalled.stdout + "\n---stderr---\n" + uninstalled.stderr, encoding="utf-8"
    )
    if uninstalled.returncode != 0 and "release: not found" not in uninstalled.stderr.lower():
        logger.error("DCH controller uninstall failed; see sanitized helm-uninstall.log")
        return False

    data = marker.get("data", {})
    owned_crds = [name for name in data.get("owned-crds", "").split(",") if name in CRDS]
    if not _custom_resources_empty(oc):
        logger.error("Preserving DCH CRDs because custom resources appeared during cleanup")
        return False
    for crd in owned_crds:
        current = subprocess.run(
            [*oc, "get", "crd", crd, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if current.returncode != 0:
            if "not found" in current.stderr.lower():
                continue
            raise RuntimeError(f"could not inspect run-owned CRD {crd}")
        current_labels = json.loads(current.stdout).get("metadata", {}).get("labels", {})
        if current_labels.get(RUN_LABEL) != owner_run_id:
            logger.info("Preserving CRD %s because its ownership label changed", crd)
            continue
        deleted = subprocess.run(
            [*oc, "delete", "crd", crd, "--wait=true", "--timeout=120s"],
            capture_output=True,
            text=True,
            timeout=135,
        )
        if deleted.returncode != 0 and "not found" not in deleted.stderr.lower():
            raise RuntimeError(f"could not delete run-owned CRD {crd}")

    marker_deleted = subprocess.run(
        [
            *oc,
            "delete",
            "configmap",
            _marker_name(owner_run_id),
            "--namespace",
            namespace,
            "--ignore-not-found",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if marker_deleted.returncode != 0:
        raise RuntimeError("could not remove DCH controller ownership marker")
    _write_result(
        art,
        {
            "namespace": namespace,
            "release": RELEASE,
            "run_owned": True,
            "status": "CLEANED",
            "owned_crds": owned_crds,
        },
    )
    logger.info("Removed run-owned DCH controller, cluster RBAC, and CRDs")
    return True


if HAS_DSL:

    @entrypoint
    def run(
        *,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        owner_run_id: str,
        artifact_dir: str | None = None,
    ):
        return execute_tasks(locals())

    @task
    def uninstall_controller_task(args, _ctx):
        if not _uninstall_controller(
            kubeconfig=args.kubeconfig,
            target_context=args.target_context,
            expected_api_server=args.expected_api_server,
            namespace=args.namespace,
            owner_run_id=args.owner_run_id,
            artifact_dir=args.artifact_dir,
        ):
            raise RuntimeError("DCH controller cleanup refused to remove a controller still in use")

else:

    def run(
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
        namespace: str = "opendatahub",
        owner_run_id: str = "",
        artifact_dir: str | None = None,
    ) -> bool:
        return _uninstall_controller(
            kubeconfig=kubeconfig,
            target_context=target_context,
            expected_api_server=expected_api_server,
            namespace=namespace,
            owner_run_id=owner_run_id,
            artifact_dir=artifact_dir,
        )
