"""Run a one-span MLflow smoke test in a disposable OpenShift workspace."""

import json
from pathlib import Path

from projects.core.dsl import always, entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import get_mlflow_deployment


@entrypoint
def run(
    *,
    mode: str = "auto",
    namespace: str = "mlflow-perf-testing",
    upstream_ref: str = "master",
    upstream_image: str = "python:3.12-slim",
) -> int:
    """Write and read one trace, then remove the smoke workspace."""
    execute_tasks(locals())
    return 0


@task
def discover_mlflow(args, ctx):
    """Resolve the server and SDK image before creating any resources."""
    deployment = None
    if args.mode == "auto":
        deployment = get_mlflow_deployment()
    ctx.backend = backend_for_mode(
        args.mode,
        args.namespace,
        upstream_ref=args.upstream_ref,
        upstream_image=args.upstream_image,
        deployment=deployment,
    )
    ctx.mode = ctx.backend.mode
    ctx.applications = ctx.backend.applications_namespace
    ctx.tracking_uri = ctx.backend.tracking_uri
    ctx.image, ctx.ref = ctx.backend.smoke_server(args)
    ctx.workspace = "smoke" if ctx.backend.workspace_header else ""
    return f"Found {ctx.mode} MLflow in {ctx.applications}"


@task
def create_workspace(args, ctx):
    """Create a new smoke namespace and grant its service account MLflow access."""
    ctx.uid = oc("create", "namespace", "smoke", "-o", "jsonpath={.metadata.uid}").stdout.strip()
    if ctx.backend.auth_enabled:
        oc("label", "namespace", "smoke", "mlflow-enabled=true")
        ctx.backend.grant_workspace_access(
            "smoke", args.artifact_dir, role="integration", name="smoke-access"
        )
        ctx.backend.grant_workspace_access(
            "smoke", args.artifact_dir, role="edit", name="smoke-edit-access"
        )
    return "Created workspace smoke"


@task
def create_client(args, ctx):
    """Start the smoke client using the deployed MLflow image."""
    manifest = render_template(
        "client.yaml.j2",
        context={
            "image": ctx.image,
            "ref": ctx.ref,
            "auth_enabled": ctx.backend.auth_enabled,
            "workspace": ctx.workspace,
        },
    )
    oc("create", "-f", "-", input_text=manifest)
    return "Created smoke client pod"


@retry(attempts=120, delay=5, backoff=1.0)
@task
def wait_for_client(args, ctx):
    """Wait for the smoke client to be ready."""
    pod = oc_get_json("pod", name="smoke", namespace="smoke")
    if condition_status(pod, "Ready") != "True":
        return False, "Waiting for smoke client"
    return "Smoke client is ready"


def _client(ctx, action, *ids):
    # Send the SDK script over stdin so Forge logs only the operation and IDs.
    result = oc(
        "exec",
        "-i",
        "-n",
        "smoke",
        "smoke",
        "--",
        "python",
        "-",
        action,
        ctx.tracking_uri,
        str(ctx.backend.auth_enabled).lower(),
        ctx.workspace,
        *ids,
        input_text=Path(__file__).with_name("client.py").read_text(encoding="utf-8"),
        timeout_seconds=420,
    )
    if action in ("create_experiment", "upload_trace"):
        if not result.stdout.strip():
            raise RuntimeError(f"Smoke client returned no IDs for {action}")
        return result.stdout.strip().splitlines()[-1]


@task
def create_experiment(args, ctx):
    """Create an experiment in the smoke workspace."""
    ctx.experiment = _client(ctx, "create_experiment")
    return f"Created experiment {ctx.experiment}"


@task
def upload_trace(args, ctx):
    """Upload one trace containing a single smoke span."""
    ctx.trace_id, ctx.span_id = json.loads(_client(ctx, "upload_trace", ctx.experiment))
    return f"Uploaded trace {ctx.trace_id} with span {ctx.span_id}"


@task
def read_trace(args, ctx):
    """Read the trace and verify the experiment, trace and span IDs."""
    _client(ctx, "read_trace", ctx.experiment, ctx.trace_id, ctx.span_id)
    return f"Verified trace {ctx.trace_id} in experiment {ctx.experiment}"


@always
@task
def delete_trace(args, ctx):
    """Delete the uploaded smoke trace."""
    if getattr(ctx, "trace_id", None):
        _client(ctx, "delete_trace", ctx.experiment, ctx.trace_id)
        return f"Deleted trace {ctx.trace_id}"


@always
@task
def delete_experiment(args, ctx):
    """Remove the smoke experiment."""
    if getattr(ctx, "experiment", None):
        _client(ctx, "delete_experiment", ctx.experiment)
        return f"Deleted experiment {ctx.experiment}"


@always
@task
def remove_workspace(args, ctx):
    """Delete only the namespace created by this invocation."""
    if not getattr(ctx, "uid", None):
        return
    namespace = oc_get_json("namespace", name="smoke", ignore_not_found=True)
    if namespace and namespace["metadata"]["uid"] == ctx.uid:
        oc("delete", "namespace", "smoke", "--timeout=300s", timeout_seconds=330)
        return "Removed workspace smoke"
