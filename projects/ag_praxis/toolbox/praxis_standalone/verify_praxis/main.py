"""Check the actual endpoints, mounted file-auth policy and PostgreSQL before load."""

import base64
import hashlib

import yaml

from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.settings import (
    CLIENT_TOKEN_KEY,
    PRAXIS_PORT,
    PRAXIS_SERVICE,
    SERVICE_CA_KEY,
    component_image,
    praxis_endpoint,
    validate_settings,
)
from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.templates import (
    praxis_configmaps,
)
from projects.cluster.toolbox.deploy_postgres import POSTGRES_PORT
from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc, oc_get_json


def _mounted_yaml(namespace, pod_name, path):
    contents = oc(
        "exec",
        "-n",
        namespace,
        "pod/" + pod_name,
        "-c",
        "praxis",
        "--",
        "cat",
        path,
        handled_secretly=True,
    ).stdout
    try:
        return yaml.safe_load(contents)
    except yaml.YAMLError:
        raise ValueError(f"Malformed YAML in {path}") from None


def _backend(namespace, service, port, container, image):
    svc = oc_get_json("service", name=service, namespace=namespace)
    if not any(p["port"] == port for p in svc["spec"]["ports"]):
        raise ValueError(f"Service/{service} must expose port {port}")
    slices = oc_get_json(
        "endpointslices", selector=f"kubernetes.io/service-name={service}", namespace=namespace
    )
    endpoints = {
        (e["targetRef"]["name"], e["targetRef"]["uid"])
        for s in slices["items"]
        if any(p["port"] == port for p in s["ports"])
        for e in s["endpoints"]
        if e.get("conditions", {}).get("ready") and e.get("targetRef", {}).get("kind") == "Pod"
    }
    if len(endpoints) != 1:
        raise ValueError(f"Expected one ready Pod endpoint for Service/{service}:{port}")
    name, uid = endpoints.pop()
    pod = oc_get_json("pod", name=name, namespace=namespace)
    status = next(c for c in pod["status"]["containerStatuses"] if c["name"] == container)
    if (
        pod["metadata"]["uid"] != uid
        or pod["metadata"].get("deletionTimestamp")
        or not status["ready"]
    ):
        raise ValueError(
            f"Expected ready {container} container on endpoint Pod/{name} with UID {uid}"
        )
    spec = next(c for c in pod["spec"]["containers"] if c["name"] == container)
    # Older Phase 1 Pods requested a tag. Compare their resolved digest as well.
    if spec["image"] != image and status["imageID"].removeprefix("docker-pullable://") != image:
        raise ValueError(f"Pod/{name} is running a different {container} image")
    return pod


@entrypoint
def run(*, namespace: str, connection: dict, stack: dict):
    """Verify a standalone Praxis stack without modifying it."""
    validate_settings(stack)
    return execute_tasks(locals())


@task
def verify_postgres_endpoint_and_storage(args, ctx):
    """Verify the ready PostgreSQL endpoint and benchmark PVCs."""
    pg = _backend(
        args.namespace,
        "postgres",
        POSTGRES_PORT,
        "postgres",
        component_image(args.stack, "postgres"),
    )
    volumes = {
        v["name"]
        for v in pg["spec"]["volumes"]
        if v.get("persistentVolumeClaim", {}).get("claimName") == "postgres-data"
    }
    server = next(c for c in pg["spec"]["containers"] if c["name"] == "postgres")
    if not any(
        mount["name"] in volumes and mount["mountPath"] == "/var/lib/pgsql/data"
        for mount in server.get("volumeMounts", [])
    ):
        raise ValueError("PostgreSQL must mount PVC/postgres-data at /var/lib/pgsql/data")
    claim = oc_get_json("pvc", name="postgres-data", namespace=args.namespace)
    if claim["metadata"].get("deletionTimestamp") or claim["status"]["phase"] != "Bound":
        raise ValueError("postgres-data must be Bound and available")
    results = oc_get_json("pvc", name=args.connection["results_pvc"], namespace=args.namespace)
    if results["status"]["phase"] not in ("Bound", "Pending"):
        raise ValueError("Results claim is unavailable")

    ctx.postgres_pod = pg["metadata"]["name"]


@task
def verify_simulator_model_and_latency(args, ctx):
    """Verify the simulator endpoint, model and inter-token latency."""
    simulator = _backend(
        args.namespace,
        args.stack["simulator"]["name"],
        8000,
        "sim",
        component_image(args.stack, "simulator"),
    )
    flags = next(c for c in simulator["spec"]["containers"] if c["name"] == "sim")["args"]
    if f"--model={args.connection['model']}" not in flags:
        raise ValueError("The selected simulator does not serve the requested benchmark model")
    expected_itl = f"--inter-token-latency={args.stack['simulator']['inter_token_latency']}"
    actual_itl = [arg for arg in flags if arg.startswith("--inter-token-latency=")]
    if actual_itl != [expected_itl]:
        raise ValueError(f"Simulator Pod must specify {expected_itl} for this deployment")


@task
def verify_praxis_endpoint(args, ctx):
    """Verify the serving Praxis Pod identity and configured image."""
    gateway = _backend(
        args.namespace, PRAXIS_SERVICE, PRAXIS_PORT, "praxis", component_image(args.stack, "praxis")
    )
    ctx.gateway_pod = gateway["metadata"]["name"]


@task
def verify_mounted_configuration_and_ca(args, ctx):
    """Compare the mounted Praxis and policy files and check the injected CA."""
    for manifest in praxis_configmaps(args.namespace, args.stack["simulator"]["name"]):
        key, expected = next(iter(manifest["data"].items()))
        folder = "/etc/praxis/config/" if key == "praxis.yaml" else "/etc/praxis/"
        if _mounted_yaml(args.namespace, ctx.gateway_pod, folder + key) != yaml.safe_load(expected):
            raise ValueError(f"Mounted {key} differs from the selected standalone configuration")
    ca = oc_get_json("configmap", name=args.connection["ca_configmap"], namespace=args.namespace)
    if not ca.get("data", {}).get(SERVICE_CA_KEY):
        raise ValueError("Client service CA bundle is missing")


@task
def verify_file_auth_credential(args, ctx):
    """Check the client credential against the mounted key directory."""
    client = oc_get_json(
        "secret",
        name=args.connection["client_secret"],
        namespace=args.namespace,
        handled_secretly=True,
    )
    if not client.get("data", {}).get(CLIENT_TOKEN_KEY):
        raise ValueError(f"Client Secret must contain {CLIENT_TOKEN_KEY}")
    token = base64.b64decode(client["data"][CLIENT_TOKEN_KEY], validate=True)
    directory = _mounted_yaml(
        args.namespace, ctx.gateway_pod, "/etc/praxis/file-auth/api-keys.yaml"
    )
    if not isinstance(directory, dict) or not isinstance(directory.get("keys"), list):
        raise ValueError("Praxis file-auth directory is malformed")
    fingerprint = "sha256:" + hashlib.sha256(token).hexdigest()
    if not token or not any(
        isinstance(record, dict) and record.get("hash") == fingerprint
        for record in directory["keys"]
    ):
        raise ValueError("GuideLLM credential does not match the directory mounted by Praxis")


@task
def verify_postgres_login_over_tls(args, ctx):
    """Verify the application login with read-only SQL over TLS."""
    # The password stays inside the database container. Check the same Service DNS and CA as Praxis.
    sql = """SELECT current_setting('server_version_num')::int / 10000 = 18
        AND current_user = 'praxis' AND current_database() = 'praxis'
        AND (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid());"""
    command = f"""export PGPASSWORD="$POSTGRESQL_PASSWORD" PGSSLMODE=verify-full
export PGSSLROOTCERT=/etc/postgres-ca/service-ca.crt PGCONNECT_TIMEOUT=10
export PGOPTIONS='-c default_transaction_read_only=on'
exec psql -XAtqw -v ON_ERROR_STOP=1 -h "$1" -p {POSTGRES_PORT} -U praxis -d praxis"""
    value = oc(
        "exec",
        "-i",
        "-n",
        args.namespace,
        "pod/" + ctx.postgres_pod,
        "-c",
        "postgres",
        "--",
        "sh",
        "-ec",
        command,
        "check",
        f"postgres.{args.namespace}.svc",
        input_text=sql,
        handled_secretly=True,
    ).stdout.strip()
    if value != "t":
        raise ValueError("PostgreSQL 18 application login or verified TLS check failed")
    return f"Verified standalone Praxis at {praxis_endpoint(args.namespace)}"
