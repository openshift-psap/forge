"""Read-only diagnostics for label-scoped Deployments, Services and their Pods.

Shared by the standalone Praxis stack and the PostgreSQL toolbox: captured
resources, descriptions and logs are stored verbatim, and only Forge-owned
workloads are captured (owner-label match), which must not contain secrets
by construction.
"""

import json
import logging
from subprocess import TimeoutExpired

from projects.core.dsl.utils import write_text, write_yaml
from projects.core.dsl.utils.k8s import matches_declared_fields, oc

logger = logging.getLogger("DSL")


def controller_uid(obj, kind):
    return next(
        (
            ref["uid"]
            for ref in obj["metadata"].get("ownerReferences", [])
            if ref.get("controller") and ref["kind"] == kind
        ),
        None,
    )


def _read(namespace, *command):
    try:
        result = oc(
            *command,
            "-n",
            namespace,
            check=False,
            timeout_seconds=10,
            log_stdout=False,
            log_stderr=False,
        )
    except (TimeoutExpired, OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot capture %s %s: %s", namespace, command, type(exc).__name__)
        return None
    if result.returncode:
        logger.warning("Cannot capture %s %s: exit %s", namespace, command, result.returncode)
        return None
    return result.stdout


def _get(namespace, *resource):
    raw = _read(namespace, "get", *resource, "-o", "json")
    if raw is None:
        return {}
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        logger.warning("Invalid JSON capturing %s %s", namespace, resource)
    return {}


def capture_claim(args, name, claim_name):
    """Save only the requested PVC's binding information, without metadata or data contents."""
    claim = _get(args.namespace, "pvc", claim_name)
    if not claim:
        return
    spec = claim.get("spec", {})
    status = claim.get("status", {})
    try:
        write_yaml(
            args.artifact_dir / "artifacts" / name / "pvc.yaml",
            {
                "name": claim_name,
                "storageClassName": spec.get("storageClassName"),
                "volumeName": spec.get("volumeName"),
                "phase": status.get("phase"),
                "capacity": (status.get("capacity") or {}).get("storage"),
            },
        )
    except OSError as exc:
        logger.warning("Cannot write diagnostics for PVC/%s: %s", claim_name, type(exc).__name__)


def capture_workload(args, name, container, *, owner, expected_uids=None, init_container=None):
    """Capture labeled resources and their children. If UIDs are supplied, require a match."""
    directory = args.artifact_dir / "artifacts" / name
    try:
        _capture(directory, args.namespace, name, container, owner, expected_uids, init_container)
    except OSError as exc:
        logger.warning("Cannot write diagnostics for %s: %s", name, type(exc).__name__)


def _capture(directory, namespace, name, container, owner, expected_uids, init_container):
    def save(kind, obj):
        resource = obj["metadata"]["name"]
        stem = f"{kind}-{resource}"
        write_yaml(directory / f"{stem}.yaml", obj)
        description = _read(namespace, "describe", kind, resource)
        if description:
            write_text(directory / f"{stem}.txt", description)

    def owned(kind):
        # A provisioning task may have failed before establishing ownership.
        if expected_uids is not None and not expected_uids.get(kind):
            return None
        obj = _get(namespace, kind, name)
        meta = obj.get("metadata", {})
        if (
            meta.get("name") == name
            and meta.get("uid")
            and (expected_uids is None or meta["uid"] == expected_uids[kind])
            and owner
            and matches_declared_fields(owner, meta.get("labels", {}))
        ):
            save(kind, obj)
            return meta["uid"]
        return None

    owned("service")
    deployment_uid = owned("deployment")
    if not deployment_uid:
        return

    selector = f"app={name}"
    revisions = set()
    for rs in _get(namespace, "replicasets", "-l", selector).get("items", []):
        if controller_uid(rs, "Deployment") == deployment_uid:
            save("replicaset", rs)
            revisions.add(rs["metadata"]["uid"])

    for pod in _get(namespace, "pods", "-l", selector).get("items", []):
        if controller_uid(pod, "ReplicaSet") not in revisions:
            continue
        save("pod", pod)
        _save_logs(directory, namespace, pod, container)
        if init_container:
            _save_logs(directory, namespace, pod, init_container, init=True)


def _save_logs(directory, namespace, pod, container, *, init=False):
    pod_name = pod["metadata"]["name"]
    key = "initContainerStatuses" if init else "containerStatuses"
    statuses = pod.get("status", {}).get(key, [])
    stem = f"{pod_name}-{container}" if init else pod_name
    streams = {"": ()}
    if any(c["name"] == container and c.get("restartCount", 0) for c in statuses):
        streams["-previous"] = ("--previous",)
    for suffix, flags in streams.items():
        logs = _read(namespace, "logs", pod_name, "-c", container, "--tail=200", *flags)
        if logs:
            write_text(directory / f"{stem}{suffix}.log", logs)
