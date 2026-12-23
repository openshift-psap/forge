"""Remove the MLflow controller while preserving shared APIs and namespaces."""

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    PLATFORM_OWNER,
    existing_dsc,
    operator_removed,
    owned,
    set_mlflow_state,
)


@entrypoint
def run(*, mode: str = "rhoai", dsc: str = "default-dsc") -> int:
    """Remove the MLflow operator after the last benchmark.

    Args:
        mode: rhoai or standalone, matching install_platform.
        dsc: DataScienceCluster containing the RHOAI MLflow component.
    """
    execute_tasks(locals())
    return 0


@task
def remove_operator(args, ctx):
    """Disable the DSC component or delete the Forge standalone controller."""
    if args.mode not in APPLICATIONS:
        raise ValueError("Choose rhoai or standalone")
    ctx.namespace = APPLICATIONS[args.mode]
    if oc_get_json("crd", name=CRD, ignore_not_found=True) and oc_get_json(CRD)["items"]:
        raise RuntimeError("MLflow instances still exist. Run cleanup_test_resources first.")
    other = APPLICATIONS["standalone" if args.mode == "rhoai" else "rhoai"]
    if oc_get_json("deployment", name=CONTROLLER, namespace=other, ignore_not_found=True):
        raise RuntimeError(f"Operator is in {other}. Check --mode before cleanup.")
    if args.mode == "rhoai":
        instance = existing_dsc(args.dsc)
        if instance:
            set_mlflow_state(instance, "Removed")
        return "Requested removal of the RHOAI MLflow component"

    owned("deployment", CONTROLLER, "standalone", ctx.namespace, label=PLATFORM_OWNER)
    oc(
        "delete",
        "deployment",
        "-n",
        ctx.namespace,
        "-l",
        f"{PLATFORM_OWNER}=standalone",
        "--ignore-not-found",
        "--wait=false",
    )
    return "Requested standalone controller deletion"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_operator_removal(args, ctx):
    """Let the operator finish before removing its permissions."""
    return operator_removed(ctx.namespace)


@task
def remove_supporting_resources(args, ctx):
    """Delete only labeled standalone resources, retaining shared CRDs."""
    if args.mode == "standalone":
        selector = f"{PLATFORM_OWNER}=standalone"
        oc(
            "delete",
            "service,serviceaccount,configmap,networkpolicy,role,rolebinding",
            "-n",
            ctx.namespace,
            "-l",
            selector,
            "--ignore-not-found",
        )
        oc("delete", "clusterrole,clusterrolebinding", "-l", selector, "--ignore-not-found")
    return "MLflow platform cleanup complete"


if __name__ == "__main__":
    run.main()
