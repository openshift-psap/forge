"""Create the isolated Phase 1 application or check an existing deployment."""

import base64
import hashlib
import json
import re
import secrets

from projects.cluster.toolbox import deploy_postgres
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import matches_declared_fields, oc
from projects.kserve.toolbox.deploy_k8s_vllm_sim.retain import check_pair

from .manifest_checks import storage_bytes
from .resources import (
    check_existing,
    check_serving_certificate,
    create,
    delete,
    lookup,
    matches_existing,
)
from .settings import (
    CLIENT_TOKEN_KEY,
    OWNER,
    PRAXIS_SERVICE,
    validate_settings,
)
from .templates import render_group

DIRECTORY = "praxis-file-directory"


def _claims(namespace, connection, stack):
    for claim, role in (("postgres-data", "postgres"), (connection["results_pvc"], "results")):
        storage = stack[role]["storage"]
        size = storage["size"]
        storage_class = storage["class"]
        if storage_class == "" or storage_bytes(size) <= 0:
            raise ValueError(
                f"Set a nonempty storage class or null, and a positive size for {claim}"
            )
        yield {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": claim, "namespace": namespace},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "volumeMode": "Filesystem",
                "storageClassName": storage_class,
                "resources": {"requests": {"storage": size}},
            },
        }


def render_stack(*, namespace, connection, stack):
    """Render the public namespaced application and claims, without accessing a cluster."""
    validate_settings(stack)
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", namespace):
        raise ValueError("Invalid benchmark namespace")
    if connection["ca_configmap"] in ("praxis-file-policy", "praxis-file-config"):
        raise ValueError("CA ConfigMap conflicts with a Praxis configuration name")
    if connection["results_pvc"] == "postgres-data":
        raise ValueError("Use separate results and database PVCs")
    if connection["client_secret"] in (
        DIRECTORY,
        "praxis-db",
        "praxis-serving-cert",
        "postgres-serving-cert",
    ):
        raise ValueError("Client Secret name conflicts with another operand Secret")
    objects = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}}]
    objects.extend(
        claim
        for claim in _claims(namespace, connection, stack)
        if claim["spec"]["storageClassName"] is not None
    )
    for group in ("postgres", "simulator", "file-auth", "praxis"):
        objects.extend(render_group(group, namespace, connection, stack))
    for obj in objects:
        obj["metadata"].setdefault("labels", {}).update(OWNER)
    return objects


def _get_secret(namespace, name):
    return lookup({"kind": "Secret", "metadata": {"name": name, "namespace": namespace}})


def _validate_secret(obj, keys):
    if (
        obj.get("type") != "Opaque"
        or not obj.get("immutable")
        or not matches_declared_fields(OWNER, obj["metadata"].get("labels", {}))
        or obj["metadata"].get("deletionTimestamp")
        or set(obj.get("data", {})) != set(keys)
    ):
        raise ValueError(f"Unexpected ownership or fields on Secret/{obj['metadata']['name']}")
    return {k: base64.b64decode(obj["data"][k], validate=True) for k in keys}


def _setup_secrets(namespace, connection, existing_deployments, *, artifact_dir):
    client = connection["client_secret"]
    required = {
        "praxis-db": ("password", "instance"),
        client: (CLIENT_TOKEN_KEY,),
        DIRECTORY: ("api-keys.yaml",),
    }
    existing_data = {}
    for name, keys in required.items():
        existing = _get_secret(namespace, name)
        if existing:
            existing_data[name] = _validate_secret(existing, keys)
    if "postgres" in existing_deployments and "praxis-db" not in existing_data:
        raise ValueError(
            "Recover the missing PostgreSQL Secret for the existing database Deployment"
        )
    if "praxis" in existing_deployments and existing_data.keys() != required.keys():
        raise ValueError("Recover the missing credentials for the existing Praxis Deployment")
    if DIRECTORY in existing_data and client not in existing_data:
        raise ValueError(
            "File-auth directory exists without its client Secret; recover the matching credential"
        )
    db = existing_data.get("praxis-db", {})
    if db and not (
        re.fullmatch(rb"[a-f0-9]{64}", db["password"])
        and re.fullmatch(rb"[a-f0-9]{32}", db["instance"])
    ):
        raise ValueError("Invalid managed PostgreSQL credential fields")
    token = (
        existing_data[client][CLIENT_TOKEN_KEY]
        if client in existing_data
        else ("sk-oai-" + secrets.token_hex(32)).encode()
    )
    if not re.fullmatch(rb"sk-oai-[a-f0-9]{64}", token):
        raise ValueError("Invalid managed file-auth token format")
    directory = {
        "keys": [
            {
                "hash": "sha256:" + hashlib.sha256(token).hexdigest(),
                "username": f"system:serviceaccount:{namespace}:praxis-benchmark-owner",
                "groups": ["praxis-benchmark"],
            }
        ]
    }
    if (
        DIRECTORY in existing_data
        and json.loads(existing_data[DIRECTORY]["api-keys.yaml"]) != directory
    ):
        raise ValueError("File-auth client and directory Secrets do not match")
    desired = {
        "praxis-db": {
            "password": secrets.token_hex(32).encode(),
            "instance": secrets.token_hex(16).encode(),
        },
        client: {CLIENT_TOKEN_KEY: token},
        DIRECTORY: {"api-keys.yaml": json.dumps(directory).encode()},
    }
    for name, values in desired.items():
        if name in existing_data:
            continue

        secret_obj = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "immutable": True,
            "metadata": {"name": name, "namespace": namespace, "labels": OWNER},
            "data": {k: base64.b64encode(v).decode("ascii") for k, v in values.items()},
        }
        create(secret_obj, artifact_dir=artifact_dir)


@entrypoint
def run(*, namespace: str, connection: dict, stack: dict):
    """Prepare the namespace, credentials and configuration for the standalone stack."""
    return execute_tasks(locals())


@task
def inspect_existing_resources(args, ctx):
    """Check ownership, serving certificates, storage and the simulator before the first write."""
    namespace, connection, stack = args.namespace, args.connection, args.stack
    objects = render_stack(namespace=namespace, connection=connection, stack=stack)
    # Inspect all names before the first application write. No apply, replace or delete.
    external_claims = [
        p for p in _claims(namespace, connection, stack) if p["spec"]["storageClassName"] is None
    ]
    for claim in external_claims:
        existing = lookup(claim)
        if not existing:
            raise ValueError(
                f"Operator-provided PVC/{claim['metadata']['name']} is missing in {namespace}"
            )
        check_existing(claim, existing)
    sim_name = stack["simulator"]["name"]
    gateway_owned = {
        ("Service", PRAXIS_SERVICE),
        ("Deployment", "praxis"),
    }
    delegated = {
        ("Deployment", "postgres"),
        ("Service", "postgres"),
        ("ConfigMap", connection["ca_configmap"]),
        ("Deployment", sim_name),
        ("Service", sim_name),
    } | gateway_owned
    missing = []
    running = {}
    drifted = []
    for obj in objects:
        existing = lookup(obj)
        if not existing:
            missing.append(obj)
            continue
        key = (obj["kind"], obj["metadata"]["name"])
        if key not in delegated:
            if matches_existing(obj, existing):
                running[key] = existing
            else:
                drifted.append(obj)
        elif key in gateway_owned:
            # The gateway toolbox rewrites drift later in the provision sequence.
            matches_existing(obj, existing)
            running[key] = existing
        else:
            # Retain-policy owners never reconcile these; refuse to run against their drift.
            check_existing(obj, existing)
            running[key] = existing
    if ("Namespace", namespace) in running:
        deploy_postgres.check_consumers(
            namespace, "postgres-data", running.get(("Deployment", "postgres"))
        )
    check_pair(running.get(("Deployment", sim_name)), running.get(("Service", sim_name)))
    # OpenShift's service-ca signs into named Secrets. Refuse to claim unrelated certificates.
    for service in ("postgres", PRAXIS_SERVICE):
        check_serving_certificate(namespace, service, running.get(("Service", service)))
    for storage_class in {
        o["spec"]["storageClassName"] for o in missing if o["kind"] == "PersistentVolumeClaim"
    }:
        oc("get", "storageclass", storage_class, "-o", "name")
    ctx.namespace_to_create = objects[0] if objects[0] in missing else None
    ctx.existing_deployments = [name for kind, name in running if kind == "Deployment"]
    ctx.to_create = [
        obj
        for obj in missing
        if obj["kind"] != "Namespace" and (obj["kind"], obj["metadata"]["name"]) not in delegated
    ]
    ctx.to_replace = drifted


@task
def ensure_namespace(args, ctx):
    """Create the benchmark namespace if missing."""
    if ctx.namespace_to_create:
        create(ctx.namespace_to_create, artifact_dir=args.artifact_dir)


@task
def ensure_credentials(args, ctx):
    """Verify existing credentials and create missing Secrets without recording their contents."""
    _setup_secrets(
        args.namespace, args.connection, ctx.existing_deployments, artifact_dir=args.artifact_dir
    )


@task
def ensure_claims_and_configuration(args, ctx):
    """Create missing application claims and ConfigMaps, and rewrite drifted ones."""
    for obj in ctx.to_create:
        create(obj, artifact_dir=args.artifact_dir)
    for obj in ctx.to_replace:
        delete(obj)
        create(obj, artifact_dir=args.artifact_dir)
