"""Deploy the disposable PostgreSQL instance for the MLflow benchmark."""

import re
from decimal import Decimal

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import oc, oc_apply
from projects.mlflow.toolbox.infra import deployment_ready
from projects.mlflow.toolbox.stack import IMAGES, manifest_dir

POSTGRESQL_DEFAULTS = {
    "shared_buffers": "128MB",
    "max_wal_size": "1GB",
    "max_connections": 100,
    "memory_request": "2Gi",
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
    namespace: str,
    storage_host: str,
    image: str = IMAGES["postgresql"],
    exporter_image: str = "",
    storage_class: str = "",
    shared_buffers: str = POSTGRESQL_DEFAULTS["shared_buffers"],
    max_wal_size: str = POSTGRESQL_DEFAULTS["max_wal_size"],
    max_connections: int = POSTGRESQL_DEFAULTS["max_connections"],
    memory_request: str = POSTGRESQL_DEFAULTS["memory_request"],
):
    """Deploy PostgreSQL and enable the I/O timing used by replay diagnostics."""
    return execute_tasks(locals())


@task
def validate_parameters(args, ctx):
    """Validate the image and PostgreSQL tuning values before applying resources."""
    if not args.image.strip():
        raise ValueError("postgresql image must be non-empty")
    if not args.storage_host.strip():
        raise ValueError("storage_host must be non-empty")
    for name in ("shared_buffers", "max_wal_size"):
        value = getattr(args, name)
        if not isinstance(value, str) or not _PG_SIZE_RE.fullmatch(value):
            raise ValueError(f"{name} must be a PostgreSQL memory size such as 128MB or 1GB")
    if type(args.max_connections) is not int or not 1 <= args.max_connections <= 262143:
        raise ValueError("max_connections must be an integer between 1 and 262143")
    if args.memory_request and (
        not isinstance(args.memory_request, str)
        or not _K8S_MEMORY_RE.fullmatch(args.memory_request)
    ):
        raise ValueError("memory_request must be a Kubernetes memory quantity")
    ctx.src_dir = manifest_dir(args.artifact_dir)


@task
def apply_postgresql(args, ctx):
    """Apply the PostgreSQL volume, deployment and service."""
    rendered = render_template(
        "postgresql.yaml.j2",
        context={
            "namespace": args.namespace,
            "image": args.image,
            "exporter": args.exporter_image,
            "storage_host": args.storage_host,
            "storage_class": args.storage_class,
            "shared_buffers": args.shared_buffers,
            "max_wal_size": args.max_wal_size,
            "max_connections": args.max_connections,
            "memory_request": args.memory_request,
        },
    )
    for manifest in yaml.safe_load_all(rendered):
        oc_apply(ctx.src_dir / f"postgresql-{manifest['kind']}.yaml", manifest)
    return f"Applied PostgreSQL with image {args.image}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_postgresql(args, ctx):
    """Wait for the PostgreSQL Deployment to finish rolling out."""
    if not deployment_ready("postgresql", args.namespace):
        return False, "Waiting for postgresql"
    return "PostgreSQL is available"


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
            _pg_size_bytes(args.shared_buffers),
            _pg_size_bytes(args.max_wal_size),
            args.max_connections,
        )
    )
    if settings != expected:
        return (
            False,
            "Waiting for PostgreSQL shared_buffers|max_wal_size|max_connections: "
            f"{settings} (expected {expected})",
        )
    return "PostgreSQL shared buffers, WAL size and connection limit are active"
