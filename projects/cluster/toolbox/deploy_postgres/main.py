"""Provision a single PostgreSQL server using an existing PVC and credential Secret."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from projects.cluster.toolbox.workloads import capture_claim, capture_workload
from projects.core.dsl import always, entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils import write_yaml
from projects.core.dsl.utils.k8s import matches_declared_fields, oc, oc_get_json

POSTGRES_PORT = 5432
DEFAULT_LABELS = {"app.kubernetes.io/managed-by": "forge"}


def render(
    *,
    namespace,
    image,
    pvc,
    credential_secret_name,
    ca_configmap,
    username,
    database,
    resource_labels=None,
):
    text = render_template(
        "postgres.yaml.j2",
        locals() | {"postgres_port": POSTGRES_PORT},
        templates_dir=Path(__file__).with_name("templates"),
    )
    objects = list(yaml.safe_load_all(text))
    for obj in objects:
        obj["metadata"].setdefault("labels", {}).update(resource_labels or DEFAULT_LABELS)
    return objects


def _owned_by(obj, kind, uids):
    return any(
        owner.get("controller") and owner["kind"] == kind and owner["uid"] in uids
        for owner in obj["metadata"].get("ownerReferences", [])
    )


def _owned_replica_sets(namespace, deployment):
    if deployment is None:
        return set()
    items = oc_get_json("replicasets", namespace=namespace, selector="app=postgres")["items"]
    return {
        rs["metadata"]["uid"]
        for rs in items
        if _owned_by(rs, "Deployment", {deployment["metadata"]["uid"]})
    }


def check_consumers(namespace, pvc, deployment):
    """Reject an existing bare server or another workload using the requested disk."""
    owned = _owned_replica_sets(namespace, deployment)
    for pod in oc_get_json("pods", namespace=namespace)["items"]:
        meta = pod["metadata"]
        uses_claim = any(
            v.get("persistentVolumeClaim", {}).get("claimName") == pvc
            for v in pod["spec"].get("volumes", [])
        )
        if (
            uses_claim
            or meta["name"] == "postgres"
            or meta.get("labels", {}).get("app") == "postgres"
        ):
            if not _owned_by(pod, "ReplicaSet", owned):
                raise ValueError(
                    f"Pod/{meta['name']} conflicts with PostgreSQL or PVC/{pvc}; use reuse for an existing server"
                )


def _lookup(obj):
    return oc_get_json(
        obj["kind"],
        name=obj["metadata"]["name"],
        namespace=obj["metadata"]["namespace"],
        ignore_not_found=True,
    )


def _check(obj, live):
    if live is not None and (
        live["metadata"].get("deletionTimestamp") or not matches_declared_fields(obj, live)
    ):
        raise ValueError(
            f"Existing {obj['kind']}/{obj['metadata']['name']} differs from the requested PostgreSQL resources"
        )


def _ensure(obj):
    live = _lookup(obj)
    if live is None:
        result = oc(
            "create",
            "-f",
            "-",
            "-o",
            "json",
            input_text=json.dumps(obj),
            check=False,
            log_stdout=False,
        )
        if result.returncode == 0:
            live = json.loads(result.stdout)
        elif "(AlreadyExists)" in result.stderr:
            live = _lookup(obj)
            if live is None:
                raise RuntimeError("PostgreSQL resource disappeared during concurrent creation")
        else:
            raise RuntimeError(
                f"Creating {obj['kind']}/{obj['metadata']['name']} failed: {result.stderr}"
            )
    _check(obj, live)
    return live


@entrypoint
def run(
    *,
    namespace: str,
    image: str,
    pvc: str,
    credential_secret_name: str,
    ca_configmap: str,
    username: str,
    database: str,
    resource_labels: dict[str, str] | None = None,
):
    """Create or verify Service/postgres, the injected CA and Deployment/postgres."""
    return execute_tasks(locals())


def _render_sources(args):
    """Write the three desired resources before inspection, without any live Secret or CA data."""
    objects = render(
        namespace=args.namespace,
        image=args.image,
        pvc=args.pvc,
        credential_secret_name=args.credential_secret_name,
        ca_configmap=args.ca_configmap,
        username=args.username,
        database=args.database,
        resource_labels=args.resource_labels,
    )
    if [obj["kind"] for obj in objects] != ["Service", "ConfigMap", "Deployment"]:
        raise ValueError("Unexpected PostgreSQL source manifests")
    src = args.artifact_dir / "src"
    paths = (
        src / "service-postgres.yaml",
        src / "configmap-ca.yaml",
        src / "deployment-postgres.yaml",
    )
    for path, obj in zip(paths, objects, strict=True):
        write_yaml(path, obj)
    return paths


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@task
def inspect_resources(args, ctx):
    """Check credentials, storage, serving certificate and existing resources before creating anything."""
    ctx.service_path, ctx.ca_path, ctx.deployment_path = _render_sources(args)
    service, ca, deployment = map(_load, (ctx.service_path, ctx.ca_path, ctx.deployment_path))
    for obj in (service, ca, deployment):
        _check(obj, _lookup(obj))
    claim = oc_get_json("pvc", name=args.pvc, namespace=args.namespace)
    if (
        claim["metadata"].get("deletionTimestamp")
        or claim.get("status", {}).get("phase") == "Lost"
        or claim["spec"].get("volumeMode", "Filesystem") != "Filesystem"
    ):
        raise ValueError(f"PVC/{args.pvc} must be a usable filesystem claim")
    secret = oc_get_json(
        "secret", name=args.credential_secret_name, namespace=args.namespace, handled_secretly=True
    )
    if secret["metadata"].get("deletionTimestamp") or not all(
        secret.get("data", {}).get(key) for key in ("password", "instance")
    ):
        raise ValueError(
            f"Secret/{args.credential_secret_name} requires password and instance keys"
        )
    cert = oc_get_json(
        "secret",
        name="postgres-serving-cert",
        namespace=args.namespace,
        ignore_not_found=True,
        handled_secretly=True,
    )
    if cert:
        live_service = _lookup(service)
        uid = live_service["metadata"]["uid"] if live_service else None
        meta = cert["metadata"]
        if not uid or not (
            meta.get("annotations", {}).get("service.beta.openshift.io/originating-service-uid")
            == uid
            or any(
                o.get("kind") == "Service" and o.get("uid") == uid
                for o in meta.get("ownerReferences", [])
            )
        ):
            raise ValueError("Serving certificate does not belong to Service/postgres")
    check_consumers(args.namespace, args.pvc, _lookup(deployment))


@task
def prepare_service(args, ctx):
    """Create or verify the database Service and service CA bundle."""
    ctx.service_uid = _ensure(_load(ctx.service_path))["metadata"]["uid"]
    _ensure(_load(ctx.ca_path))


@task
def prepare_deployment(args, ctx):
    """Check the volume consumers again immediately before creating the server."""
    deployment = _load(ctx.deployment_path)
    check_consumers(args.namespace, args.pvc, _lookup(deployment))
    ctx.deployment_uid = _ensure(deployment)["metadata"]["uid"]


def _progress(args, ctx, *, ready):
    deployment = oc_get_json(
        "Deployment", name="postgres", namespace=args.namespace, ignore_not_found=True
    )
    if (
        not deployment
        or deployment["metadata"]["uid"] != ctx.deployment_uid
        or deployment["metadata"].get("deletionTimestamp")
    ):
        raise RuntimeError("Deployment/postgres disappeared, was replaced or is terminating")
    replica_sets = _owned_replica_sets(args.namespace, deployment)
    pods = [
        p
        for p in oc_get_json("pods", namespace=args.namespace, selector="app=postgres")["items"]
        if _owned_by(p, "ReplicaSet", replica_sets)
    ]
    if not pods:
        conditions = deployment.get("status", {}).get("conditions", [])
        reason = ", ".join(c.get("message", c.get("reason", "")) for c in conditions)
        return False, f"Deployment/postgres has no Pod yet. {reason}"
    if len(pods) != 1:
        raise RuntimeError("Expected exactly one PostgreSQL Pod")
    pod = pods[0]
    name, status = pod["metadata"]["name"], pod.get("status", {})
    phase = status.get("phase", "Pending")
    if ready and pod["metadata"]["uid"] != ctx.running_uid:
        raise RuntimeError("PostgreSQL Pod was replaced while waiting for readiness")
    if phase in ("Failed", "Succeeded") or pod["metadata"].get("deletionTimestamp"):
        raise RuntimeError(f"Pod/{name} is terminal or terminating ({phase})")
    states = status.get("initContainerStatuses", []) + status.get("containerStatuses", [])
    for c in states:
        if c["restartCount"]:
            raise RuntimeError(
                f"Pod/{name} container {c['name']} restarted {c['restartCount']} time(s)"
            )
    conditions = status.get("conditions", [])
    pg = next((c for c in status.get("containerStatuses", []) if c["name"] == "postgres"), {})
    running = phase == "Running" and "running" in pg.get("state", {})
    if running and (
        not ready
        or (
            pg.get("ready")
            and any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)
        )
    ):
        ctx.running_uid = pod["metadata"]["uid"]
        return f"Pod/{name} is {'1/1 Ready' if ready else 'Running'}"
    reasons = [c.get("state", {}).get("waiting", {}).get("reason") for c in states]
    reasons.extend(c.get("message") or c.get("reason") for c in conditions if c["status"] != "True")
    return False, f"Pod/{name} {phase}: " + (
        ", ".join(filter(None, reasons)) or "waiting for PostgreSQL"
    )


@retry(attempts=13, delay=5, backoff=1)
@task
def wait_postgres_running(args, ctx):
    """Allow about a minute for PostgreSQL to start."""
    return _progress(args, ctx, ready=False)


@retry(attempts=61, delay=5, backoff=1)
@task
def wait_postgres_ready(args, ctx):
    """Allow about five minutes for the running Pod to become Ready."""
    return _progress(args, ctx, ready=True)


@always
@task
def capture_postgres_state(args, ctx):
    """Collect the server rollout, including failures in the TLS key init container."""
    capture_workload(
        args,
        "postgres",
        "postgres",
        owner=args.resource_labels or DEFAULT_LABELS,
        expected_uids={
            "service": getattr(ctx, "service_uid", None),
            "deployment": getattr(ctx, "deployment_uid", None),
        },
        init_container="prepare-server-key",
    )


@always
@task
def capture_postgres_storage(args, ctx):
    """Record only the binding details of the named database claim."""
    capture_claim(args, "postgres", args.pvc)


if __name__ == "__main__":
    run.main()
