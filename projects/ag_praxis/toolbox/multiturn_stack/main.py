"""Create the isolated Phase 1 application or check an existing deployment."""

import base64
import hashlib
import json
import re
import secrets

from projects.cluster.toolbox import deploy_postgres
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import matches_declared_fields, oc
from projects.kserve.toolbox.deploy_k8s_vllm_sim import main as deploy_sim_command
from projects.kserve.toolbox.deploy_k8s_vllm_sim.retain import check_pair

from .manifest_checks import storage_bytes
from .resources import check_existing, create, lookup
from .templates import (
    CLIENT_TOKEN_KEY,
    OWNER,
    PRAXIS_SERVICE,
    postgres_settings,
    render_group,
    validate_settings,
)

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


def _setup_secrets(namespace, connection, existing_deployments):
    client = connection["client_secret"]
    required = {
        "praxis-db": ("password", "instance"),
        client: (CLIENT_TOKEN_KEY,),
        DIRECTORY: ("api-keys.yaml",),
    }
    data = {}
    for name, keys in required.items():
        existing = _get_secret(namespace, name)
        if existing:
            data[name] = _validate_secret(existing, keys)
    if "postgres" in existing_deployments and "praxis-db" not in data:
        raise ValueError(
            "Recover the missing PostgreSQL Secret for the existing database Deployment"
        )
    if "praxis" in existing_deployments and data.keys() != required.keys():
        raise ValueError("Recover the missing credentials for the existing Praxis Deployment")
    if DIRECTORY in data and client not in data:
        raise ValueError(
            "File-auth directory exists without its client Secret; recover the matching credential"
        )
    db = data.get("praxis-db", {})
    if db and not (
        re.fullmatch(rb"[a-f0-9]{64}", db["password"])
        and re.fullmatch(rb"[a-f0-9]{32}", db["instance"])
    ):
        raise ValueError("Invalid managed PostgreSQL credential fields")
    token = (
        data[client][CLIENT_TOKEN_KEY]
        if client in data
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
    if DIRECTORY in data and json.loads(data[DIRECTORY]["api-keys.yaml"]) != directory:
        raise ValueError("File-auth client and directory Secrets do not match")
    new = {
        "praxis-db": {
            "password": secrets.token_hex(32).encode(),
            "instance": secrets.token_hex(16).encode(),
        },
        client: {CLIENT_TOKEN_KEY: token},
        DIRECTORY: {"api-keys.yaml": json.dumps(directory).encode()},
    }
    for name, values in new.items():
        if name not in data:
            create(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "type": "Opaque",
                    "immutable": True,
                    "metadata": {"name": name, "namespace": namespace, "labels": OWNER},
                    "data": {k: base64.b64encode(v).decode("ascii") for k, v in values.items()},
                }
            )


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
    missing = []
    running = {}
    for obj in objects:
        existing = lookup(obj)
        if existing:
            check_existing(obj, existing)
            running[obj["kind"], obj["metadata"]["name"]] = existing
        else:
            missing.append(obj)
    if ("Namespace", namespace) in running:
        deploy_postgres.check_consumers(
            namespace, "postgres-data", running.get(("Deployment", "postgres"))
        )
    sim_name = stack["simulator"]["name"]
    check_pair(running.get(("Deployment", sim_name)), running.get(("Service", sim_name)))
    # OpenShift's service-ca signs into named Secrets. Refuse to claim unrelated certificates.
    for service in ("postgres", PRAXIS_SERVICE):
        cert = _get_secret(namespace, service + "-serving-cert")
        if cert:
            uid = running.get(("Service", service), {}).get("metadata", {}).get("uid")
            meta = cert["metadata"]
            if not uid or not (
                any(
                    o.get("uid") == uid and o.get("kind") == "Service"
                    for o in meta.get("ownerReferences", [])
                )
                or meta.get("annotations", {}).get(
                    "service.beta.openshift.io/originating-service-uid"
                )
                == uid
            ):
                raise ValueError(f"Existing serving Secret does not belong to Service/{service}")
    for storage_class in {
        o["spec"]["storageClassName"] for o in missing if o["kind"] == "PersistentVolumeClaim"
    }:
        oc("get", "storageclass", storage_class, "-o", "name")
    ctx.namespace_to_create = objects[0] if objects[0] in missing else None
    ctx.existing_deployments = [name for kind, name in running if kind == "Deployment"]
    delegated = {
        ("Deployment", "postgres"),
        ("Service", "postgres"),
        ("ConfigMap", connection["ca_configmap"]),
        ("Deployment", sim_name),
        ("Service", sim_name),
        ("Deployment", "praxis"),
    }
    ctx.to_create = [
        obj
        for obj in missing
        if obj["kind"] != "Namespace" and (obj["kind"], obj["metadata"]["name"]) not in delegated
    ]


@task
def ensure_namespace(args, ctx):
    """Create the benchmark namespace if missing."""
    if ctx.namespace_to_create:
        create(ctx.namespace_to_create)


@task
def ensure_credentials(args, ctx):
    """Verify existing credentials and create missing Secrets without recording their contents."""
    _setup_secrets(args.namespace, args.connection, ctx.existing_deployments)


@task
def ensure_claims_and_configuration(args, ctx):
    """Create missing application claims, ConfigMaps and the Praxis Service."""
    for obj in ctx.to_create:
        create(obj)


@entrypoint
def prepare(*, namespace: str, connection: dict, stack: dict, lifecycle: str, stage: str = "all"):
    """Compatibility entrypoint for previous standalone lifecycle callers."""
    from projects.ag_praxis.toolbox import prepare_praxis, verify_praxis

    inputs = dict(namespace=namespace, connection=connection, stack=stack)
    if lifecycle == "reuse":
        return verify_praxis.run(**inputs)
    if lifecycle != "provision":
        raise ValueError("multiturn.lifecycle must be reuse or provision")
    if stage not in ("all", "dependencies", "gateway"):
        raise ValueError("Unknown standalone provision stage")
    if stage != "gateway":
        dependencies = run(**inputs)
        if stage == "dependencies":
            return dependencies
        deploy_postgres.run(**postgres_settings(**inputs))
        deploy_sim_command.run(
            namespace=namespace,
            model_name=connection["model"],
            **stack["simulator"],
            existing_policy="retain",
            resource_labels=OWNER,
        )
    prepare_praxis.run(**inputs)
    return verify_praxis.run(**inputs)
