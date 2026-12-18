"""Run a one-span MLflow smoke test in a disposable OpenShift workspace."""

import json
from pathlib import Path

from projects.core.dsl import always, entrypoint, execute_tasks, retry, task
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.infra import (
    get_mlflow_deployment,
    mlflow_role_binding,
)


@entrypoint
def run() -> int:
    """Write and read one trace, then remove the smoke workspace."""
    execute_tasks(locals())
    return 0


@task
def discover_mlflow(args, ctx):
    """Resolve the server and SDK image before creating any resources."""
    deployment = get_mlflow_deployment()
    namespace = deployment["metadata"]["namespace"]
    ctx.applications = namespace
    ctx.tracking_uri = f"https://mlflow.{namespace}.svc:8443/mlflow"
    containers = deployment["spec"]["template"]["spec"]["containers"]
    ctx.image = next(c["image"] for c in containers if c["name"] == "mlflow")
    return f"Found MLflow in {namespace}"


@task
def create_workspace(args, ctx):
    """Create a new smoke namespace and grant its service account MLflow access."""
    ctx.uid = oc("create", "namespace", "smoke", "-o", "jsonpath={.metadata.uid}").stdout.strip()
    oc("label", "namespace", "smoke", "mlflow-enabled=true")
    oc_apply(
        args.artifact_dir / "mlflow-access.yaml",
        mlflow_role_binding("smoke", ctx.applications, "integration", name="smoke-access"),
    )
    oc_apply(
        args.artifact_dir / "mlflow-edit-access.yaml",
        mlflow_role_binding("smoke", ctx.applications, "edit", name="smoke-edit-access"),
    )
    return "Created workspace smoke"


@task
def create_client(args, ctx):
    """Start the smoke client using the deployed MLflow image."""
    manifest = render_template("client.yaml.j2", context={"image": ctx.image})
    oc("create", "-f", "-", input_text=manifest)
    return "Created smoke client pod"


@retry(attempts=60, delay=3, backoff=1.0)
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
