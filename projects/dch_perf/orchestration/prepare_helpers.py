"""Prepare helpers — DCS resolve and namespace deletion (short fns)."""

from __future__ import annotations

import hashlib
import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[3]
RUN_LABEL = "dch.openshift-psap.org/run-id"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"


def _is_not_found(stderr: str) -> bool:
    value = stderr.lower()
    return any(
        marker in value
        for marker in (
            "not found",
            "could not find the requested resource",
            "no matches for kind",
            "doesn't have a resource type",
        )
    )


def run_id() -> str:
    """Return a non-secret, stable owner id shared by all Fournos phases."""
    source = os.environ.get("FJOB_NAME") or os.environ.get("DCH_RUN_ID")
    if not source:
        raise RuntimeError("FJOB_NAME or DCH_RUN_ID is required for run-scoped cleanup")
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:20]


def pick_manifest() -> str:
    """Return the DCS manifest shipped with this Forge project."""
    manifest = (
        ROOT
        / "projects"
        / "dch_perf"
        / "orchestration"
        / "manifests"
        / "dataconnectservice.yaml.j2"
    )
    if not manifest.is_file():
        raise FileNotFoundError(f"DCH DataConnectService template is missing: {manifest}")
    return str(manifest)


def resolve_dcs_namespace(cfg: dict, cluster: dict) -> str | None:
    dcs = "default-dataconnectservice"
    ns = cfg.get("namespace", "opendatahub") if isinstance(cfg, dict) else "opendatahub"
    try:
        base = _oc_base(cluster)
        r = subprocess.run(
            [*base, "get", "dataconnectservice", dcs, "-n", ns, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode == 0:
            import json

            resource = json.loads(r.stdout)
            ready = any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in (resource.get("status") or {}).get("conditions", [])
            )
            if not ready:
                raise RuntimeError(
                    f"DataConnectService {ns}/{dcs} exists but is not Ready; refusing to overwrite it"
                )
            logger.info("DCS already Ready in configured namespace %s — skipping apply", ns)
            return ns
        if not _is_not_found(r.stderr):
            raise RuntimeError(f"could not inspect DataConnectService {ns}/{dcs}: {r.stderr[:400]}")
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"timed out inspecting DataConnectService in {ns}") from exc
    return None


def delete_owned_dcs(namespace: str, cluster: dict, owner_id: str) -> None:
    """Delete the configured DCS only when this run created and labeled it."""
    from projects.dch_perf.orchestration.target import _verify_api_server

    _verify_api_server(cluster)
    base = _oc_base(cluster)
    name = "default-dataconnectservice"
    result = subprocess.run(
        [*base, "get", "dataconnectservice", name, "-n", namespace, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        if _is_not_found(result.stderr):
            logger.info("Cleanup: no DataConnectService found in %s", namespace)
            return
        raise RuntimeError(
            f"could not inspect DataConnectService {namespace}/{name}: {result.stderr[:400]}"
        )

    import json

    try:
        resource = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse DataConnectService metadata in {namespace}") from exc
    labels = (resource.get("metadata") or {}).get("labels") or {}
    if labels.get(RUN_LABEL) != owner_id:
        logger.info(
            "Cleanup: preserving DataConnectService %s/%s not owned by this run", namespace, name
        )
        return

    deleted = subprocess.run(
        [
            *base,
            "delete",
            "dataconnectservice",
            name,
            "-n",
            namespace,
            "--ignore-not-found",
            "--wait=true",
            "--timeout=180s",
        ],
        capture_output=True,
        text=True,
        timeout=195,
    )
    if deleted.returncode != 0:
        raise RuntimeError(
            f"could not delete run-owned DataConnectService {namespace}/{name}: {deleted.stderr[:400]}"
        )
    logger.info("Cleanup: deleted run-owned DataConnectService %s/%s", namespace, name)


def delete_owned_database_secret(namespace: str, cluster: dict, owner_id: str) -> None:
    """Delete the temporary DCH database Secret only when this run created it."""
    from projects.dch_perf.orchestration.target import _verify_api_server

    _verify_api_server(cluster)
    base = _oc_base(cluster)
    name = "dch-database-config"
    result = subprocess.run(
        [*base, "get", "secret", name, "--namespace", namespace, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        if _is_not_found(result.stderr):
            logger.info("Cleanup: no DCH database Secret found in %s", namespace)
            return
        raise RuntimeError("could not inspect the DCH database Secret")

    import json

    try:
        secret = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DCH database Secret metadata") from exc
    labels = secret.get("metadata", {}).get("labels", {})
    if labels.get(RUN_LABEL) != owner_id:
        logger.info("Cleanup: preserving DCH database Secret not owned by this run")
        return
    deleted = subprocess.run(
        [*base, "delete", "secret", name, "--namespace", namespace, "--ignore-not-found"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if deleted.returncode != 0:
        raise RuntimeError("could not delete the run-owned DCH database Secret")
    logger.info("Cleanup: deleted run-owned DCH database Secret in %s", namespace)


def owned_namespaces(cluster: dict, owner_id: str) -> list[str]:
    """List only namespaces explicitly created by this DCH Forge run."""
    from projects.dch_perf.orchestration.target import _verify_api_server

    _verify_api_server(cluster)
    base = _oc_base(cluster)
    result = subprocess.run(
        [
            *base,
            "get",
            "namespaces",
            "-l",
            f"{RUN_LABEL}={owner_id}",
            "-o",
            "jsonpath={.items[*].metadata.name}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        raise RuntimeError(f"could not list run-owned namespaces: {result.stderr[:400]}")
    return result.stdout.split()


def delete_namespace(ns: str, cluster: dict, owner_id: str) -> None:
    """Delete a namespace only while its run ownership label still matches."""
    from projects.dch_perf.orchestration.target import _verify_api_server

    _verify_api_server(cluster)
    base = _oc_base(cluster)
    current = subprocess.run(
        [*base, "get", "namespace", ns, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if current.returncode != 0:
        if "not found" in current.stderr.lower():
            logger.info("Cleanup: namespace %s is already absent", ns)
            return
        raise RuntimeError(f"could not inspect namespace {ns}: {current.stderr[:400]}")
    import json

    try:
        namespace = json.loads(current.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse namespace metadata for {ns}") from exc
    labels = namespace.get("metadata", {}).get("labels", {})
    if labels.get(RUN_LABEL) != owner_id:
        logger.info("Cleanup: preserving namespace %s not owned by this run", ns)
        return

    result = subprocess.run(
        [
            *base,
            "delete",
            "namespace",
            ns,
            "--ignore-not-found",
            "--wait=true",
            "--timeout=120s",
        ],
        capture_output=True,
        text=True,
        timeout=150,
    )
    if result.returncode != 0:
        raise RuntimeError(f"could not delete run-owned namespace {ns}: {result.stderr[:400]}")
    logger.info("Cleanup: deleted run-owned namespace %s", ns)


def _oc_base(cluster: dict) -> list[str]:
    base = ["oc"]
    if cluster.get("kubeconfig"):
        base += ["--kubeconfig", str(cluster["kubeconfig"])]
    if cluster.get("target_context"):
        base += ["--context", str(cluster["target_context"])]
    return base
