"""Prepare the shared MLflow benchmark namespace, backend, workers, and credentials."""

import json
import re

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    OWNER,
    assign_worker_roles,
    check_operator_access,
    get_mlflow_deployment,
    owned,
)
from projects.mlflow.toolbox.stack import (
    IMAGES,
    manifest_dir,
)
from projects.mlflow.toolbox.stack import (
    ensure_credentials as create_credentials,
)


@entrypoint
def run(
    *,
    namespace: str = "mlflow-perf-testing",
    mode: str = "auto",
    mlflow_image: str = IMAGES["mlflow"],
    upstream_ref: str = "",
    upstream_image: str = IMAGES["upstream_runtime"],
    replicas: int = 1,
    workers: int = 8,
):
    """Prepare shared state consumed by the component deployment toolboxes."""
    return execute_tasks(locals())


@task
def validate_parameters(args, ctx):
    """Validate the deployment mode and resolve the MLflow backend."""
    if (
        not re.fullmatch(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?", args.namespace)
        or args.namespace in APPLICATIONS.values()
    ):
        raise ValueError("Use a dedicated, valid benchmark namespace")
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
    if ctx.mode == "standalone":
        check_operator_access(controller)
    if ctx.backend.operator_managed:
        owned(CRD, "mlflow", args.namespace)
    ctx.src_dir = manifest_dir(args.artifact_dir)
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


@task
def ensure_credentials(args, ctx):
    """Reuse credentials on retries and keep secret payloads out of artifacts."""
    return create_credentials(args.namespace, ctx.applications)
