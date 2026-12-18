"""Deploy a disposable MLflow server and its storage on a prepared platform."""

import base64
import json
import re
from collections import Counter
from pathlib import Path
from secrets import token_hex

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    OWNER,
    check_operator_access,
    deployment_ready,
    get_mlflow_deployment,
    mlflow_role_binding,
    owned,
)

IMAGES = yaml.safe_load(Path(__file__).with_name("images.yaml").read_text())


@entrypoint
def run(
    *,
    namespace: str = "mlflow-perf-testing",
    replicas: int = 1,
    workers: int = 8,
    collector_image: str = IMAGES["collector"],
    mlflow_image: str = IMAGES["mlflow"],
    postgresql_image: str = IMAGES["postgresql"],
    postgres_exporter_image: str = "",
    seaweedfs_image: str = IMAGES["seaweedfs"],
    aws_cli_image: str = IMAGES["aws_cli"],
) -> int:
    """Deploy PostgreSQL, SeaweedFS and MLflow.

    Args:
        namespace: Dedicated disposable database and artifact namespace.
        workers: MLflow server processes per replica.
        collector_image: OpenTelemetry Collector Contrib image.
        replicas: Number of MLflow tracking server pods.
        mlflow_image: Server image required for standalone mode.
        postgresql_image: OpenShift-compatible PostgreSQL image.
        postgres_exporter_image: Optional PostgreSQL metrics sidecar.
        seaweedfs_image: SeaweedFS server image.
        aws_cli_image: AWS CLI image for creating the artifact bucket.
    """
    execute_tasks(locals())
    return 0


@task
def validate_parameters(args, ctx):
    """Validate the deployment mode and images before touching the cluster."""
    if (
        not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", args.namespace)
        or args.namespace in APPLICATIONS.values()
    ):
        raise ValueError("Use a dedicated, valid benchmark namespace")
    if not all(
        image.strip()
        for image in (
            args.postgresql_image,
            args.seaweedfs_image,
            args.aws_cli_image,
            args.collector_image,
        )
    ):
        raise ValueError("Storage and bucket initialization images must be non-empty")
    controller = get_mlflow_deployment(CONTROLLER)
    ctx.applications = controller["metadata"]["namespace"]
    ctx.mode = next(mode for mode, ns in APPLICATIONS.items() if ns == ctx.applications)
    if ctx.mode == "rhoai" and args.mlflow_image:
        raise ValueError("RHOAI manages the server image")
    if ctx.mode == "standalone" and not args.mlflow_image.strip():
        raise ValueError("Standalone mode requires --mlflow-image")
    if ctx.mode == "standalone":
        check_operator_access(controller)
    owned(CRD, "mlflow", args.namespace)
    ctx.src_dir = args.artifact_dir / "src"
    ctx.src_dir.mkdir(parents=True, exist_ok=True)
    return f"Using the {ctx.mode} operator in {ctx.applications}"


@task
def select_workers(args, ctx):
    """Reserve one worker for storage and load generation, the rest for MLflow."""
    if args.workers < 1 or args.replicas < 1:
        raise ValueError("MLflow workers and replicas must be positive")
    nodes = oc_get_json("nodes", selector="node-role.kubernetes.io/worker")["items"]
    workers = sorted(
        (node["metadata"]["labels"]["kubernetes.io/hostname"], node["metadata"]["name"])
        for node in nodes
        if condition_status(node, "Ready") == "True"
        and not node["spec"].get("unschedulable")
        and not any(
            t["effect"] in ("NoSchedule", "NoExecute") for t in node["spec"].get("taints", [])
        )
    )
    if len(workers) < 2:
        raise RuntimeError(
            "MLflow needs at least two schedulable workers including one for storage"
        )
    ctx.storage_host = workers[0][0]
    ctx.mlflow_workers = dict(workers[1:])
    return f"PostgreSQL and SeaweedFS on {ctx.storage_host}, MLflow on {list(ctx.mlflow_workers)}"


@task
def ensure_namespace(args, ctx):
    """Create the disposable namespace without adopting an existing project."""
    if owned("namespace", args.namespace, ctx.mode):
        return f"Reusing namespace {args.namespace}"
    manifest = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": args.namespace, "labels": {OWNER: ctx.mode}},
    }
    oc("create", "-f", "-", input_text=json.dumps(manifest))
    return f"Created namespace {args.namespace}"


@task
def grant_mlflow_access(args, ctx):
    """Bind the default service account to MLflow's integration role."""
    binding = mlflow_role_binding(
        args.namespace, ctx.applications, "integration", f"{args.namespace}-access"
    )
    oc_apply(ctx.src_dir / "mlflow-access.yaml", binding)
    return f"Granted {args.namespace}/default MLflow integration access"


def credentials(namespace, name, owner, data, claim=None):
    existing = owned("secret", name, owner, namespace)
    if existing:
        return {key: base64.b64decode(existing["data"][key]).decode() for key in data}
    if claim and oc_get_json("pvc", name=claim, namespace=namespace, ignore_not_found=True):
        raise RuntimeError(f"Missing credentials for existing volume {claim}")
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace, "labels": {OWNER: owner}},
        "stringData": data,
    }
    oc("create", "-f", "-", input_text=json.dumps(secret), handled_secretly=True)
    return data


@task
def ensure_credentials(args, ctx):
    """Reuse credentials on retries and keep secret payloads out of artifacts."""
    ns = args.namespace
    pg = credentials(
        ns,
        "postgresql",
        ns,
        {
            "POSTGRESQL_USER": "mlflow",
            "POSTGRESQL_DATABASE": "mlflow",
            "POSTGRESQL_PASSWORD": token_hex(32),
        },
        claim="postgresql",
    )
    s3 = credentials(
        ns,
        "forge-mlflow-s3",
        ns,
        {
            "AWS_ACCESS_KEY_ID": token_hex(16),
            "AWS_SECRET_ACCESS_KEY": token_hex(32),
            "MLFLOW_S3_ENDPOINT_URL": f"http://seaweedfs.{ns}.svc:9000",
        },
        claim="seaweedfs",
    )
    uri = f"postgresql://mlflow:{pg['POSTGRESQL_PASSWORD']}@postgresql.{ns}.svc:5432/mlflow?sslmode=disable"
    for name, data in (("forge-mlflow-db", {"backend-store-uri": uri}), ("forge-mlflow-s3", s3)):
        if credentials(ctx.applications, name, ns, data) != data:
            raise RuntimeError(f"Existing {name} does not match storage credentials")

    return "Database and artifact credentials are ready"


@task
def apply_postgresql(args, ctx):
    """Apply the PostgreSQL volume, deployment and service."""
    rendered = render_template(
        "postgresql.yaml.j2",
        context={
            "namespace": args.namespace,
            "image": args.postgresql_image,
            "exporter": args.postgres_exporter_image,
            "storage_host": ctx.storage_host,
        },
    )
    for manifest in yaml.safe_load_all(rendered):
        oc_apply(ctx.src_dir / f"postgresql-{manifest['kind']}.yaml", manifest)
    return f"Applied PostgreSQL with image {args.postgresql_image}"


@task
def apply_seaweedfs(args, ctx):
    """Apply SeaweedFS and restrict access to the S3 endpoint."""
    rendered = render_template(
        "seaweedfs.yaml.j2",
        context={
            "namespace": args.namespace,
            "applications": ctx.applications,
            "image": args.seaweedfs_image,
            "storage_host": ctx.storage_host,
        },
    )
    for manifest in yaml.safe_load_all(rendered):
        oc_apply(ctx.src_dir / f"seaweedfs-{manifest['kind']}.yaml", manifest)
    return f"Applied SeaweedFS with image {args.seaweedfs_image}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_storage(args, ctx):
    """Wait for both storage deployments to finish rolling out."""
    for name in ("postgresql", "seaweedfs"):
        if not deployment_ready(name, args.namespace):
            return False, f"Waiting for {name} in {args.namespace}"
    return "PostgreSQL and SeaweedFS are available"


@task
def create_bucket(args, ctx):
    """Recreate the initialization Job to ensure the artifact bucket exists."""
    manifest = yaml.safe_load(
        render_template(
            "bucket.yaml.j2",
            context={
                "namespace": args.namespace,
                "image": args.aws_cli_image,
            },
        )
    )
    oc("delete", "job/seaweedfs-init", "-n", args.namespace, "--ignore-not-found")
    oc_apply(ctx.src_dir / "bucket.yaml", manifest)
    return "Started the SeaweedFS bucket Job"


@retry(attempts=32, delay=5, backoff=1.0)
@task
def wait_for_bucket(args, ctx):
    """Fail immediately if the bucket Job reports a terminal failure."""
    job = oc_get_json("job", name="seaweedfs-init", namespace=args.namespace)
    if condition_status(job, "Failed") == "True":
        raise RuntimeError(f"Job seaweedfs-init failed in {args.namespace}")
    if condition_status(job, "Complete") != "True":
        return False, "Waiting for the SeaweedFS bucket Job"
    return "Artifact bucket is ready"


@task
def apply_collector(args, ctx):
    """Deploy the OTLP gateway in the disposable benchmark namespace."""
    rendered = render_template(
        "collector.yaml.j2",
        context={
            "namespace": args.namespace,
            "applications": ctx.applications,
            "image": args.collector_image,
            "storage_host": ctx.storage_host,
        },
    )
    for manifest in yaml.safe_load_all(rendered):
        oc_apply(
            ctx.src_dir / f"collector-{manifest['metadata']['name']}-{manifest['kind']}.yaml",
            manifest,
        )
    return "Applied OpenTelemetry Collector"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_collector(args, ctx):
    """Wait for the Collector's TLS receiver."""
    if not deployment_ready("collector", args.namespace, "collector", args.collector_image):
        return False, "Waiting for the Collector"
    return "Collector is ready"


@task
def apply_mlflow(args, ctx):
    """Apply the cluster-scoped MLflow instance."""
    owned(CRD, "mlflow", args.namespace)
    manifest = yaml.safe_load(
        render_template(
            "mlflow.yaml.j2",
            context={
                "namespace": args.namespace,
                "image": args.mlflow_image,
                "replicas": args.replicas,
                "workers": args.workers,
                "hosts": list(ctx.mlflow_workers),
            },
        )
    )
    oc_apply(ctx.src_dir / "mlflow.yaml", manifest)
    return f"Applied MLflow with {args.mlflow_image or 'the RHOAI image'}"


@retry(attempts=120, delay=5, backoff=1.0)
@task
def wait_for_mlflow(args, ctx):
    """Check the operator condition and the requested tracking server rollout."""
    instance = oc_get_json(CRD, name="mlflow")
    if condition_status(instance, "Available") != "True":
        return False, "Waiting for the MLflow instance"
    if not deployment_ready("mlflow", ctx.applications, "mlflow", args.mlflow_image):
        return False, "Waiting for the MLflow tracking server"
    pods = oc_get_json("pods", namespace=ctx.applications, selector="app=mlflow")["items"]
    counts = Counter(
        pod["spec"].get("nodeName")
        for pod in pods
        if not pod["metadata"].get("deletionTimestamp") and condition_status(pod, "Ready") == "True"
    )
    if sum(counts.values()) != args.replicas:
        return False, f"Waiting for {args.replicas} ready MLflow replicas"
    # The CR exposes affinity but no topologySpreadConstraints. Check even zero-pod workers.
    distribution = [counts[name] for name in ctx.mlflow_workers.values()]
    if sum(distribution) != args.replicas or max(distribution) - min(distribution) > 1:
        raise RuntimeError(f"Uneven MLflow placement on {ctx.mlflow_workers}: {dict(counts)}")
    distribution = {node: counts.get(node, 0) for node in ctx.mlflow_workers.values()}
    pod_summary = ", ".join(
        f"{pod['metadata']['name']}={condition_status(pod, 'Ready')}@{pod['spec'].get('nodeName', '?')}"
        for pod in pods
    )
    return (
        f"https://mlflow.{ctx.applications}.svc:8443/mlflow; "
        f"ready replicas={sum(counts.values())}/{args.replicas}; "
        f"readyByWorker={distribution}; pods=[{pod_summary}]"
    )


if __name__ == "__main__":
    run.main()
