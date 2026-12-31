"""Deploy a disposable MLflow server and its storage on a prepared platform."""

import base64
import json
import re
from decimal import Decimal
from pathlib import Path
from secrets import token_hex

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    OWNER,
    assign_worker_roles,
    check_operator_access,
    deployment_ready,
    get_mlflow_deployment,
    owned,
)

IMAGES = yaml.safe_load(Path(__file__).with_name("images.yaml").read_text())
POSTGRESQL_DEFAULTS = {
    "shared_buffers": "16GB",
    "max_wal_size": "16GB",
    "max_connections": 300,
    "memory_request": "24Gi",
}
_PG_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?(?:kb|mb|gb|tb)$", re.IGNORECASE)
_K8S_MEMORY_RE = re.compile(r"^\d+(?:\.\d+)?(?:Ki|Mi|Gi|Ti|K|M|G|T)?$")
_PG_SIZE_FACTORS = {
    "kb": 1024,
    "mb": 1024**2,
    "gb": 1024**3,
    "tb": 1024**4,
}


def _pg_size_bytes(value: str) -> int:
    """Convert a validated PostgreSQL size to bytes for settings verification."""
    return int(Decimal(value[:-2]) * _PG_SIZE_FACTORS[value[-2:].lower()])


@entrypoint
def run(
    *,
    namespace: str = "mlflow-perf-testing",
    replicas: int = 1,
    workers: int = 8,
    collector_replicas: int = 2,
    collector_batch_size: int = 5,
    collector_batch_timeout: str = "1s",
    collector_queue_size: int = 1000,
    collector_image: str = IMAGES["collector"],
    mlflow_image: str = IMAGES["mlflow"],
    postgresql_image: str = IMAGES["postgresql"],
    postgres_exporter_image: str = "",
    seaweedfs_image: str = IMAGES["seaweedfs"],
    aws_cli_image: str = IMAGES["aws_cli"],
    mode: str = "auto",
    upstream_ref: str = "",
    upstream_image: str = IMAGES["upstream_runtime"],
    storage_class: str = "",
    postgresql_shared_buffers: str = POSTGRESQL_DEFAULTS["shared_buffers"],
    postgresql_max_wal_size: str = POSTGRESQL_DEFAULTS["max_wal_size"],
    postgresql_max_connections: int = POSTGRESQL_DEFAULTS["max_connections"],
    postgresql_memory_request: str = POSTGRESQL_DEFAULTS["memory_request"],
) -> int:
    """Deploy PostgreSQL, SeaweedFS and MLflow.

    Args:
        namespace: Dedicated disposable database and artifact namespace.
        workers: MLflow server processes per replica.
        collector_replicas: Number of OpenTelemetry Collector pods.
        collector_batch_size: Batch size and maximum batch size, in spans.
        collector_batch_timeout: Maximum time the batch processor waits before exporting.
        collector_queue_size: Exporter queue capacity per Collector, in batches.
        collector_image: OpenTelemetry Collector Contrib image.
        replicas: Number of MLflow tracking server pods.
        mlflow_image: Server image required for standalone mode.
        postgresql_image: OpenShift-compatible PostgreSQL image.
        postgres_exporter_image: Optional PostgreSQL metrics sidecar.
        seaweedfs_image: SeaweedFS server image.
        aws_cli_image: AWS CLI image for creating the artifact bucket.
        mode: rhoai, standalone, upstream, or auto-detect an operator installation.
        upstream_ref: MLflow Git branch or full commit SHA to install for upstream mode.
        upstream_image: Python runtime image used to install and run upstream MLflow.
        storage_class: Optional Kubernetes StorageClass for the PostgreSQL and SeaweedFS PVCs.
        postgresql_shared_buffers: PostgreSQL shared_buffers setting, e.g. 128MB.
        postgresql_max_wal_size: PostgreSQL max_wal_size setting, e.g. 1GB.
        postgresql_max_connections: PostgreSQL max_connections setting.
        postgresql_memory_request: Optional Kubernetes memory request for PostgreSQL.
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
    selected_mode = getattr(args, "mode", "auto")
    if selected_mode not in ("auto", "upstream", *APPLICATIONS):
        raise ValueError(f"Choose one of {', '.join((*APPLICATIONS, 'upstream', 'auto'))}")
    if selected_mode == "upstream":
        if args.upstream_ref != "master" and not re.fullmatch(r"[0-9a-f]{40}", args.upstream_ref):
            raise ValueError(
                "Upstream mode requires 'master' or a full 40-character MLflow Git SHA"
            )
        if not args.upstream_image.strip():
            raise ValueError("Upstream mode requires a Python runtime image")
        ctx.backend = backend_for_mode(
            selected_mode,
            args.namespace,
            upstream_ref=args.upstream_ref,
            upstream_image=args.upstream_image,
        )
        controller = None
    else:
        controller = get_mlflow_deployment(CONTROLLER)
        controller_namespace = controller["metadata"]["namespace"]
        detected_mode = next(
            (mode for mode, namespace in APPLICATIONS.items() if namespace == controller_namespace),
            None,
        )
        if detected_mode is None:
            raise RuntimeError(f"Unsupported MLflow operator namespace {controller_namespace}")
        if selected_mode not in ("auto", *APPLICATIONS):
            raise ValueError(f"Choose one of {', '.join((*APPLICATIONS, 'upstream', 'auto'))}")
        if selected_mode != "auto" and selected_mode != detected_mode:
            raise RuntimeError(
                f"Configured mode {selected_mode} does not match the installed {detected_mode} operator"
            )
        ctx.backend = backend_for_mode(
            detected_mode,
            args.namespace,
            applications_namespace=controller_namespace,
        )

    ctx.mode = ctx.backend.mode
    ctx.applications = ctx.backend.applications_namespace
    if ctx.mode == "rhoai" and args.mlflow_image:
        raise ValueError("RHOAI manages the server image")
    if ctx.mode == "standalone" and not args.mlflow_image.strip():
        raise ValueError("Standalone mode requires --mlflow-image")
    for name in (
        "collector_replicas",
        "collector_batch_size",
        "collector_queue_size",
    ):
        value = getattr(args, name)
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if (
        not isinstance(args.collector_batch_timeout, str)
        or not args.collector_batch_timeout.strip()
    ):
        raise ValueError("collector_batch_timeout must be a non-empty duration string")
    for key in ("shared_buffers", "max_wal_size"):
        name = f"postgresql_{key}"
        value = getattr(args, name, POSTGRESQL_DEFAULTS[key])
        if not isinstance(value, str) or not _PG_SIZE_RE.fullmatch(value):
            raise ValueError(f"{name} must be a PostgreSQL memory size such as 128MB or 1GB")
    max_connections = getattr(
        args, "postgresql_max_connections", POSTGRESQL_DEFAULTS["max_connections"]
    )
    if type(max_connections) is not int or not 1 <= max_connections <= 262143:
        raise ValueError("postgresql_max_connections must be an integer between 1 and 262143")
    memory_request = getattr(
        args, "postgresql_memory_request", POSTGRESQL_DEFAULTS["memory_request"]
    )
    if memory_request and (
        not isinstance(memory_request, str) or not _K8S_MEMORY_RE.fullmatch(memory_request)
    ):
        raise ValueError("postgresql_memory_request must be a Kubernetes memory quantity")
    if ctx.mode == "standalone":
        check_operator_access(controller)
    if ctx.backend.operator_managed:
        owned(CRD, "mlflow", args.namespace)
    ctx.src_dir = args.artifact_dir / "src"
    ctx.src_dir.mkdir(parents=True, exist_ok=True)
    if not ctx.backend.operator_managed:
        return f"Using upstream MLflow ref {args.upstream_ref} in {ctx.applications}"
    return f"Using the {ctx.mode} operator in {ctx.applications}"


@task
def select_workers(args, ctx):
    """Reserve one worker for PostgreSQL, one for load generation, the rest for MLflow."""
    if args.workers < 1 or args.replicas < 1:
        raise ValueError("MLflow workers and replicas must be positive")
    nodes = oc_get_json("nodes", selector="node-role.kubernetes.io/worker")["items"]
    roles = assign_worker_roles(nodes)
    ctx.storage_host = roles["storage_host"]
    ctx.load_host = roles["load_host"]
    ctx.mlflow_workers = roles["mlflow_workers"]
    return (
        f"PostgreSQL on {ctx.storage_host}, k6/SeaweedFS/Collector on {ctx.load_host}, "
        f"MLflow on {list(ctx.mlflow_workers)}"
    )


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
    return ctx.backend.grant_workspace_access(args.namespace, ctx.src_dir)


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
            "storage_class": args.storage_class,
            "shared_buffers": getattr(
                args, "postgresql_shared_buffers", POSTGRESQL_DEFAULTS["shared_buffers"]
            ),
            "max_wal_size": getattr(
                args, "postgresql_max_wal_size", POSTGRESQL_DEFAULTS["max_wal_size"]
            ),
            "max_connections": getattr(
                args, "postgresql_max_connections", POSTGRESQL_DEFAULTS["max_connections"]
            ),
            "memory_request": getattr(
                args, "postgresql_memory_request", POSTGRESQL_DEFAULTS["memory_request"]
            ),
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
            "load_host": ctx.load_host,
            "storage_class": args.storage_class,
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
def enable_io_timing(args, ctx):
    """Apply timing to the disposable PostgreSQL instance before MLflow connects."""
    ctx.psql = [
        "exec",
        "-n",
        args.namespace,
        "deployment/postgresql",
        "-c",
        "postgresql",
        "--",
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "mlflow",
    ]
    # ALTER SYSTEM must run outside a transaction, one statement per -c.
    oc(
        *ctx.psql,
        "-c",
        "ALTER SYSTEM SET track_io_timing = on",
        "-c",
        "ALTER SYSTEM SET track_wal_io_timing = on",
        "-c",
        "SELECT pg_reload_conf()",
    )
    return "Requested PostgreSQL I/O timing and configuration reload"


@retry(attempts=10, delay=2, backoff=1.0)
@task
def verify_io_timing(args, ctx):
    """Verify both settings from a fresh connection after the asynchronous reload."""
    result = oc(
        *ctx.psql,
        "-c",
        "SELECT current_setting('track_io_timing'), current_setting('track_wal_io_timing')",
    )
    settings = result.stdout.strip()
    if settings != "on|on":
        return False, f"Waiting for PostgreSQL track_io_timing|track_wal_io_timing: {settings}"
    return "PostgreSQL block and WAL I/O timing are enabled"


@retry(attempts=10, delay=2, backoff=1.0)
@task
def verify_tuning(args, ctx):
    """Verify that the configured PostgreSQL memory and connection settings are active."""
    result = oc(
        *ctx.psql,
        "-c",
        "SELECT pg_size_bytes(current_setting('shared_buffers')),"
        " pg_size_bytes(current_setting('max_wal_size')),"
        " current_setting('max_connections')",
    )
    settings = result.stdout.strip()
    expected = "|".join(
        str(value)
        for value in (
            _pg_size_bytes(
                getattr(args, "postgresql_shared_buffers", POSTGRESQL_DEFAULTS["shared_buffers"])
            ),
            _pg_size_bytes(
                getattr(args, "postgresql_max_wal_size", POSTGRESQL_DEFAULTS["max_wal_size"])
            ),
            getattr(args, "postgresql_max_connections", POSTGRESQL_DEFAULTS["max_connections"]),
        )
    )
    if settings != expected:
        return (
            False,
            "Waiting for PostgreSQL shared_buffers|max_wal_size|max_connections: "
            f"{settings} (expected {expected})",
        )
    return "PostgreSQL shared buffers, WAL size and connection limit are active"


@task
def create_bucket(args, ctx):
    """Recreate the initialization Job to ensure the artifact bucket exists."""
    manifest = yaml.safe_load(
        render_template(
            "bucket.yaml.j2",
            context={
                "namespace": args.namespace,
                "image": args.aws_cli_image,
                "load_host": ctx.load_host,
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
            "collector_replicas": args.collector_replicas,
            "collector_batch_size": args.collector_batch_size,
            "collector_batch_timeout": args.collector_batch_timeout,
            "collector_queue_size": args.collector_queue_size,
            "hosts": [ctx.load_host],
            "trace_endpoint": ctx.backend.trace_endpoint,
            "auth_enabled": ctx.backend.auth_enabled,
            "tls_enabled": ctx.backend.metrics_tls,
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
    """Apply either the upstream server Deployment or operator-managed instance."""
    return ctx.backend.apply_server(args, ctx)


@retry(attempts=120, delay=5, backoff=1.0)
@task
def wait_for_mlflow(args, ctx):
    """Check the tracking server rollout and its worker placement."""
    return ctx.backend.wait_for_server(args, ctx)


if __name__ == "__main__":
    run.main()
