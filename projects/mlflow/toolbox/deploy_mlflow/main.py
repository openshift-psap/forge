"""Deploy the MLflow tracking server for the benchmark."""

import re

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import APPLICATIONS
from projects.mlflow.toolbox.stack import IMAGES, manifest_dir


@entrypoint
def run(
    *,
    namespace: str,
    mode: str,
    applications: str,
    mlflow_workers: dict,
    replicas: int = 1,
    workers: int = 8,
    mlflow_image: str = IMAGES["mlflow"],
    upstream_ref: str = "",
    upstream_image: str = IMAGES["upstream_runtime"],
):
    """Apply the configured MLflow backend and wait for its rollout."""
    return execute_tasks(locals())


@task
def validate_parameters(args, ctx):
    """Validate the backend settings and build the shared backend adapter."""
    if args.mode not in (*APPLICATIONS, "upstream"):
        raise ValueError(f"Choose one of {', '.join((*APPLICATIONS, 'upstream'))}")
    if args.replicas < 1 or args.workers < 1:
        raise ValueError("MLflow workers and replicas must be positive")
    if args.mode == "rhoai" and args.mlflow_image:
        raise ValueError("RHOAI manages the server image")
    if args.mode == "standalone" and not args.mlflow_image.strip():
        raise ValueError("Standalone mode requires --mlflow-image")
    if args.mode == "upstream":
        if args.upstream_ref != "master" and not re.fullmatch(r"[0-9a-f]{40}", args.upstream_ref):
            raise ValueError(
                "Upstream mode requires 'master' or a full 40-character MLflow Git SHA"
            )
        if not args.upstream_image.strip():
            raise ValueError("Upstream mode requires a Python runtime image")
    if not args.mlflow_workers:
        raise ValueError("mlflow_workers must not be empty")
    ctx.mlflow_workers = args.mlflow_workers
    ctx.backend = backend_for_mode(
        args.mode,
        args.namespace,
        applications_namespace=args.applications,
        upstream_ref=args.upstream_ref,
        upstream_image=args.upstream_image,
    )
    ctx.src_dir = manifest_dir(args.artifact_dir)


@task
def apply_mlflow(args, ctx):
    """Apply either the upstream server Deployment or operator-managed instance."""
    return ctx.backend.apply_server(args, ctx)


@retry(attempts=120, delay=5, backoff=1.0)
@task
def wait_for_mlflow(args, ctx):
    """Check the tracking server rollout and its worker placement."""
    return ctx.backend.wait_for_server(args, ctx)
