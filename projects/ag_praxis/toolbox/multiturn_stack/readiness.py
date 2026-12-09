"""Check the actual endpoints, mounted file-auth policy and PostgreSQL before load."""

import base64
import hashlib

import yaml

from projects.core.dsl.utils.k8s import oc, oc_get_json

from .templates import (
    CLIENT_TOKEN_KEY,
    PRAXIS_PORT,
    PRAXIS_SERVICE,
    SERVICE_CA_KEY,
    component_image,
    praxis_configmaps,
)


def _mounted_yaml(args, path):
    contents = oc(*args, path, handled_secretly=True).stdout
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


def verify_stack(namespace: str, connection: dict, stack: dict):
    pg = _backend(namespace, "postgres", 5432, "postgres", component_image(stack, "postgres"))
    simulator = _backend(
        namespace, stack["simulator"]["name"], 8000, "sim", component_image(stack, "simulator")
    )
    args = next(c for c in simulator["spec"]["containers"] if c["name"] == "sim")["args"]
    if f"--model={connection['model']}" not in args:
        raise ValueError("The selected simulator does not serve the requested benchmark model")
    expected_itl = f"--inter-token-latency={stack['simulator']['inter_token_latency']}"
    actual_itl = [arg for arg in args if arg.startswith("--inter-token-latency=")]
    if actual_itl != [expected_itl]:
        raise ValueError(f"Simulator Pod must specify {expected_itl} for this deployment")
    gateway = _backend(
        namespace, PRAXIS_SERVICE, PRAXIS_PORT, "praxis", component_image(stack, "praxis")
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
    claim = oc_get_json("pvc", name="postgres-data", namespace=namespace)
    if claim["metadata"].get("deletionTimestamp") or claim["status"]["phase"] != "Bound":
        raise ValueError("postgres-data must be Bound and available")
    results = oc_get_json("pvc", name=connection["results_pvc"], namespace=namespace)
    if results["status"]["phase"] not in ("Bound", "Pending"):
        raise ValueError("Results claim is unavailable")

    args = (
        "exec",
        "-n",
        namespace,
        "pod/" + gateway["metadata"]["name"],
        "-c",
        "praxis",
        "--",
        "cat",
    )
    for manifest in praxis_configmaps(namespace, stack["simulator"]["name"]):
        key, expected = next(iter(manifest["data"].items()))
        folder = "/etc/praxis/config/" if key == "praxis.yaml" else "/etc/praxis/"
        if _mounted_yaml(args, folder + key) != yaml.safe_load(expected):
            raise ValueError(f"Mounted {key} differs from the selected standalone configuration")
    ca = oc_get_json("configmap", name=connection["ca_configmap"], namespace=namespace)
    if not ca.get("data", {}).get(SERVICE_CA_KEY):
        raise ValueError("Client service CA bundle is missing")
    client = oc_get_json(
        "secret", name=connection["client_secret"], namespace=namespace, handled_secretly=True
    )
    if not client.get("data", {}).get(CLIENT_TOKEN_KEY):
        raise ValueError(f"Client Secret must contain {CLIENT_TOKEN_KEY}")
    token = base64.b64decode(client["data"][CLIENT_TOKEN_KEY], validate=True)
    directory = _mounted_yaml(args, "/etc/praxis/file-auth/api-keys.yaml")
    if not isinstance(directory, dict) or not isinstance(directory.get("keys"), list):
        raise ValueError("Praxis file-auth directory is malformed")
    fingerprint = "sha256:" + hashlib.sha256(token).hexdigest()
    if not token or not any(
        isinstance(record, dict) and record.get("hash") == fingerprint
        for record in directory["keys"]
    ):
        raise ValueError("GuideLLM credential does not match the directory mounted by Praxis")

    # The password stays inside the database container. Check the same Service DNS and CA as Praxis.
    sql = """SELECT current_setting('server_version_num')::int / 10000 = 18
        AND current_user = 'praxis' AND current_database() = 'praxis'
        AND (SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid());"""
    command = """export PGPASSWORD="$POSTGRESQL_PASSWORD" PGSSLMODE=verify-full
export PGSSLROOTCERT=/etc/postgres-ca/service-ca.crt PGCONNECT_TIMEOUT=10
export PGOPTIONS='-c default_transaction_read_only=on'
exec psql -XAtqw -v ON_ERROR_STOP=1 -h "$1" -p 5432 -U praxis -d praxis"""
    value = oc(
        "exec",
        "-i",
        "-n",
        namespace,
        "pod/" + pg["metadata"]["name"],
        "-c",
        "postgres",
        "--",
        "sh",
        "-ec",
        command,
        "check",
        f"postgres.{namespace}.svc",
        input_text=sql,
        handled_secretly=True,
    ).stdout.strip()
    if value != "t":
        raise ValueError("PostgreSQL 18 application login or verified TLS check failed")
