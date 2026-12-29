"""Remove what one DCH test created and keep the installation for the next test."""

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc
from projects.dch_perf.toolbox import CRDS, DATABASE, DATABASE_CA, DATABASE_CONFIG, DCS, owned


@entrypoint
def run(*, namespace: str):
    """Remove the DataConnectService and the database of one DCH test.

    ./bin/run_toolbox dch_perf cleanup_test_resources --namespace "$NAMESPACE"

    Args:
        namespace: Run namespace that owns the test resources.
    """
    return execute_tasks(locals())


@task
def remove_service(args, ctx):
    """Keep the controller running while it processes the singleton finalizer."""
    ns = args.namespace
    ctx.owns_namespace = owned("namespace", ns)
    if not ctx.owns_namespace:
        return
    crds = oc("get", "crd", CRDS[0], "--ignore-not-found", "-o", "name").stdout.strip()
    if crds and owned(CRDS[0], DCS, ns):
        oc("-n", ns, "delete", CRDS[0], DCS, "--timeout=180s")


@task
def remove_database(args, ctx):
    """Delete the workload before its claim. A mounted claim cannot finalize."""
    if not ctx.owns_namespace:
        return
    oc(
        "-n",
        args.namespace,
        "delete",
        f"deployment/{DATABASE}",
        f"service/{DATABASE}",
        f"configmap/{DATABASE_CA}",
        f"secret/{DATABASE_CONFIG}",
        f"secret/{DATABASE}",
        f"persistentvolumeclaim/{DATABASE}",
        "--ignore-not-found",
        "--timeout=180s",
        timeout_seconds=200,
    )


if __name__ == "__main__":
    run.main()
