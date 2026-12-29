"""Remove a disposable MLflow benchmark stack, preserving the operator."""

from projects.core.dsl import EarlyReturn, entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.infra import APPLICATIONS, CRD, OWNER, owned


@entrypoint
def run(*, namespace: str = "mlflow-perf-testing") -> int:
    """Delete the benchmark instance and its data.

    Args:
        namespace: Dedicated namespace created by prepare_stack.
    """
    execute_tasks(locals())
    return 0


@task
def check_ownership(args, ctx):
    """Confirm all resources belong to this benchmark before deleting anything."""
    ns = args.namespace
    project = oc_get_json("namespace", name=ns, ignore_not_found=True)
    if project is None:
        return EarlyReturn(f"Namespace {ns} is already removed")
    mode = project["metadata"].get("labels", {}).get(OWNER)
    if ns in APPLICATIONS.values():
        raise RuntimeError(f"Refusing to delete unrelated namespace {ns}")
    try:
        ctx.backend = backend_for_mode(mode, ns)
    except ValueError as error:
        raise RuntimeError(f"Refusing to delete unrelated namespace {ns}") from error
    ctx.applications = ctx.backend.applications_namespace
    ctx.has_instance = bool(
        ctx.backend.operator_managed
        and oc_get_json("crd", name=CRD, ignore_not_found=True)
        and owned(CRD, "mlflow", ns)
    )
    ctx.secrets = [
        name
        for name in ("forge-mlflow-db", "forge-mlflow-s3")
        if owned("secret", name, ns, ctx.applications)
    ]
    return f"Verified ownership of the {mode} benchmark in {ns}"


@task
def delete_mlflow(args, ctx):
    """Let the operator remove MLflow before removing storage."""
    if not ctx.has_instance:
        return "MLflow is already removed"
    oc("delete", f"{CRD}/mlflow", "--wait=false")
    return "Requested MLflow deletion"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_mlflow_deletion(args, ctx):
    """Wait for operator finalization."""
    if ctx.has_instance and owned(CRD, "mlflow", args.namespace):
        return False, "Waiting for the MLflow operator to finish cleanup"
    return "MLflow removed"


@task
def delete_storage(args, ctx):
    """Remove the connection Secrets and disposable PostgreSQL and SeaweedFS namespace."""
    for name in ctx.secrets:
        oc("delete", f"secret/{name}", "-n", ctx.applications, "--ignore-not-found")
    oc("delete", "namespace", args.namespace, "--wait=false")
    return f"Requested deletion of {args.namespace}"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_namespace_deletion(args, ctx):
    """Allow the next run to recreate the namespace."""
    if oc_get_json("namespace", name=args.namespace, ignore_not_found=True):
        return False, f"Waiting for namespace {args.namespace} to terminate"
    return f"Removed namespace {args.namespace}"


if __name__ == "__main__":
    run.main()
