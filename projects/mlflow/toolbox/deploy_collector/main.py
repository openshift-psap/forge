"""Deploy the OpenTelemetry Collector for the MLflow benchmark."""

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import oc_apply
from projects.mlflow.toolbox.infra import deployment_ready
from projects.mlflow.toolbox.stack import IMAGES, manifest_dir


@entrypoint
def run(
    *,
    namespace: str,
    applications: str,
    load_host: str,
    trace_endpoint: str,
    image: str = IMAGES["collector"],
    replicas: int = 2,
    batch_size: int = 5,
    batch_timeout: str = "1s",
    queue_size: int = 1000,
    auth_enabled: bool = False,
    tls_enabled: bool = False,
):
    """Deploy the OTLP gateway in the disposable benchmark namespace."""
    return execute_tasks(locals())


@task
def validate_parameters(args, ctx):
    """Validate Collector settings before applying resources."""
    if not args.image.strip():
        raise ValueError("collector image must be non-empty")
    for name in ("replicas", "batch_size", "queue_size"):
        value = getattr(args, name)
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    if not isinstance(args.batch_timeout, str) or not args.batch_timeout.strip():
        raise ValueError("batch_timeout must be a non-empty duration string")
    if not args.load_host.strip():
        raise ValueError("load_host must be non-empty")
    if not args.trace_endpoint.strip():
        raise ValueError("trace_endpoint must be non-empty")
    ctx.src_dir = manifest_dir(args.artifact_dir)


@task
def apply_collector(args, ctx):
    """Apply the Collector ConfigMap, Service and Deployment."""
    rendered = render_template(
        "collector.yaml.j2",
        context={
            "namespace": args.namespace,
            "applications": args.applications,
            "image": args.image,
            "collector_replicas": args.replicas,
            "collector_batch_size": args.batch_size,
            "collector_batch_timeout": args.batch_timeout,
            "collector_queue_size": args.queue_size,
            "hosts": [args.load_host],
            "trace_endpoint": args.trace_endpoint,
            "auth_enabled": args.auth_enabled,
            "tls_enabled": args.tls_enabled,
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
    if not deployment_ready("collector", args.namespace, "collector", args.image):
        return False, "Waiting for the Collector"
    return "Collector is ready"
