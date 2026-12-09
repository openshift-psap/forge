"""Create the isolated Phase 1 application or check an existing deployment."""

import base64
import hashlib
import json
import re
import secrets

from projects.cluster.toolbox import deploy_postgres
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import matches_declared_fields, oc, oc_get_json
from projects.kserve.toolbox.deploy_k8s_vllm_sim import main as deploy_sim_command
from projects.kserve.toolbox.deploy_k8s_vllm_sim.retain import check_pair

from .manifest_checks import (
    check_existing_claim,
    storage_bytes,
)
from .readiness import verify_stack
from .templates import (
    CLIENT_TOKEN_KEY,
    OWNER,
    PRAXIS_SERVICE,
    component_image,
    postgres_settings,
    praxis_endpoint,
    render_group,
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


def validate_settings(stack):
    for component, setting in (
        ("praxis", "multiturn.stack.praxis.image"),
        ("postgres", "multiturn.stack.postgres.image"),
        ("simulator", "platform.sim.image"),
    ):
        image = component_image(stack, component)
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"Set {setting} before prepare")
    name = stack["simulator"]["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?", name):
        raise ValueError("platform.sim.name must be a DNS Service name")
    if name in ("postgres", PRAXIS_SERVICE):
        raise ValueError("platform.sim.name conflicts with another benchmark Service")
    latency = stack["simulator"]["inter_token_latency"]
    # The simulator's --inter-token-latency flag accepts Go duration strings.
    duration = r"\+?(?:0|(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:ns|us|µs|μs|ms|s|m|h))+)"
    if not isinstance(latency, str) or not re.fullmatch(duration, latency):
        raise ValueError(
            "platform.sim.inter_token_latency must be a nonnegative duration, e.g. 15ms"
        )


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


def _lookup(obj):
    meta = obj["metadata"]
    return oc_get_json(
        obj["kind"],
        name=meta["name"],
        namespace=meta.get("namespace"),
        ignore_not_found=True,
        handled_secretly=obj["kind"] == "Secret",
    )


def _create(obj):
    # Build single-file ConfigMaps from the exact payload shown by offline render.
    if obj["kind"] == "ConfigMap" and len(obj.get("data", {})) == 1:
        filename, contents = next(iter(obj["data"].items()))
        metadata = obj["metadata"]
        result = oc(
            "create",
            "configmap",
            metadata["name"],
            "-n",
            metadata["namespace"],
            f"--from-file={filename}=/dev/stdin",
            "--dry-run=client",
            "-o",
            "json",
            input_text=contents,
            log_stdout=False,
        )
        obj = json.loads(result.stdout)
        obj["metadata"].update(metadata)
    oc(
        "create",
        "-f",
        "-",
        "-o",
        "name",
        input_text=json.dumps(obj),
        handled_secretly=obj["kind"] == "Secret",
    )


def _check_existing(wanted, actual):
    kind, name = wanted["kind"], wanted["metadata"]["name"]
    if actual["metadata"].get("deletionTimestamp"):
        raise ValueError(f"{kind}/{name} is terminating")
    if kind == "Namespace":
        return
    if kind == "PersistentVolumeClaim":
        check_existing_claim(wanted, actual)
        return
    if not matches_declared_fields(OWNER, actual["metadata"].get("labels", {})):
        raise ValueError(
            f"Existing {kind}/{name} is not owned by this provisioner; use reuse for the live stack"
        )
    if not matches_declared_fields(wanted, actual):
        raise ValueError(f"Existing {kind}/{name} differs from its reviewed manifest")


def _get_secret(namespace, name):
    return _lookup({"kind": "Secret", "metadata": {"name": name, "namespace": namespace}})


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


def _setup_secrets(namespace, connection, running):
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
    if ("Deployment", "postgres") in running and "praxis-db" not in data:
        raise ValueError(
            "Recover the missing PostgreSQL Secret for the existing database Deployment"
        )
    if ("Deployment", "praxis") in running and data.keys() != required.keys():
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
            _create(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "type": "Opaque",
                    "immutable": True,
                    "metadata": {"name": name, "namespace": namespace, "labels": OWNER},
                    "data": {k: base64.b64encode(v).decode("ascii") for k, v in values.items()},
                }
            )


def _prepare_dependencies(namespace, connection, stack):
    objects = render_stack(namespace=namespace, connection=connection, stack=stack)
    # Inspect all names before the first application write. No apply, replace or delete.
    external_claims = [
        p for p in _claims(namespace, connection, stack) if p["spec"]["storageClassName"] is None
    ]
    for claim in external_claims:
        existing = _lookup(claim)
        if not existing:
            raise ValueError(
                f"Operator-provided PVC/{claim['metadata']['name']} is missing in {namespace}"
            )
        _check_existing(claim, existing)
    missing = []
    running = {}
    for obj in objects:
        existing = _lookup(obj)
        if existing:
            _check_existing(obj, existing)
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
    if objects[0] in missing:
        _create(objects[0])
        missing.remove(objects[0])
    _setup_secrets(namespace, connection, running)
    delegated = {
        ("Deployment", "postgres"),
        ("Service", "postgres"),
        ("ConfigMap", connection["ca_configmap"]),
        ("Deployment", sim_name),
        ("Service", sim_name),
        ("Deployment", "praxis"),
    }
    for obj in missing:
        if (obj["kind"], obj["metadata"]["name"]) not in delegated:
            _create(obj)


def _start_gateway(namespace, connection, stack):
    oc(
        "rollout",
        "status",
        f"deployment/{stack['simulator']['name']}",
        "-n",
        namespace,
        "--timeout=10m",
        timeout_seconds=620,
    )
    gateway = next(
        obj
        for obj in render_group("praxis", namespace, connection, stack)
        if obj["kind"] == "Deployment"
    )
    gateway["metadata"].setdefault("labels", {}).update(OWNER)
    existing = _lookup(gateway)
    if existing:
        _check_existing(gateway, existing)
    else:
        _create(gateway)
    oc(
        "rollout",
        "status",
        "deployment/praxis",
        "-n",
        namespace,
        "--timeout=10m",
        timeout_seconds=620,
    )


@entrypoint
def prepare(*, namespace: str, connection: dict, stack: dict, lifecycle: str, stage: str = "all"):
    """Provision the benchmark namespace/application, or run a read-only reuse check."""
    return execute_tasks(locals())


@task
def prepare_application(args, ctx):
    validate_settings(args.stack)
    if args.lifecycle == "provision":
        if args.stage not in ("all", "dependencies", "gateway"):
            raise ValueError("Unknown standalone provision stage")
        if args.stage in ("all", "dependencies"):
            _prepare_dependencies(args.namespace, args.connection, args.stack)
            if args.stage == "dependencies":
                return "Standalone namespace, claims, credentials and configuration prepared"
            # Direct toolbox callers retain the complete prepare operation.
            deploy_postgres.run(**postgres_settings(args.namespace, args.connection, args.stack))
            deploy_sim_command.run(
                namespace=args.namespace,
                model_name=args.connection["model"],
                **args.stack["simulator"],
                existing_policy="retain",
                resource_labels=OWNER,
            )
        _start_gateway(args.namespace, args.connection, args.stack)
    elif args.lifecycle != "reuse":
        raise ValueError("multiturn.lifecycle must be reuse or provision")
    verify_stack(args.namespace, args.connection, args.stack)
    return f"Verified standalone Praxis at {praxis_endpoint(args.namespace)}"
