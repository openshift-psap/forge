"""Remove the DCH installation created by this job, including after partial installs."""

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils import write_json
from projects.core.dsl.utils.k8s import oc
from projects.dch_perf.toolbox import CRDS, OWNER, owned


@entrypoint
def run(*, namespace: str):
    """Remove the run namespace and the cluster-wide DCH objects labeled for this run.

    Run cleanup_test_resources first. Remaining custom resources block the removal.

    ./bin/run_toolbox dch_perf cleanup_platform --namespace "$NAMESPACE"

    Args:
        namespace: Run namespace that owns the installation.
    """
    return execute_tasks(locals())


@task
def remove_installation(args, ctx):
    ns = args.namespace
    selector = f"{OWNER}={ns}"
    kinds = "clusterrolebindings,clusterroles,customresourcedefinitions"
    objects = oc("get", kinds, "-l", selector, "-o", "name").stdout.split()
    owns_namespace = owned("namespace", ns)
    if objects or owns_namespace:
        crds = oc(
            "get",
            "crd",
            *CRDS,
            "--ignore-not-found",
            "-o",
            "custom-columns=NAME:.metadata.name",
            "--no-headers",
        ).stdout.split()
        for crd in crds:
            if oc("get", crd, "-A", "-o", "name").stdout.strip():
                raise RuntimeError(f"Preserving DCH installation because {crd} is still in use")

    if owns_namespace:
        oc("delete", "namespace", ns, "--timeout=180s")
    for resource in objects:
        kind, name = resource.split("/", 1)
        oc(
            "delete",
            kind,
            "-l",
            selector,
            f"--field-selector=metadata.name={name}",
            "--ignore-not-found",
            "--timeout=120s",
        )
    if oc("get", kinds, "-l", selector, "-o", "name").stdout.strip():
        raise RuntimeError("DCH cluster resources remain after cleanup")
    if owned("namespace", ns):
        raise RuntimeError("DCH namespace remains after cleanup")
    write_json(
        args.artifact_dir / "cleanup.json",
        {"namespace": ns, "namespace_removed": bool(owns_namespace), "removed": objects},
    )


if __name__ == "__main__":
    run.main()
