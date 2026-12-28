"""Remove only DCH resources created by this job, including after partial installs."""

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils import write_json
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.dch_perf.toolbox import CRDS, DCS, OWNER


@entrypoint
def run(*, namespace: str):
    return execute_tasks(locals())


def owned(kind, name, namespace=None):
    resource = oc_get_json(kind, name=name, namespace=namespace, ignore_not_found=True)
    if resource is None:
        return False
    if resource["metadata"].get("labels", {}).get(OWNER) != (namespace or name):
        raise RuntimeError(f"Refusing to remove {kind}/{name} owned by another run")
    return True


@task
def remove_service(args, ctx):
    """Keep the controller running while it processes the singleton finalizer."""
    ns = args.namespace
    ctx.owns_namespace = owned("namespace", ns)
    ctx.crds = oc(
        "get",
        "crd",
        *CRDS,
        "--ignore-not-found",
        "-o",
        "custom-columns=NAME:.metadata.name",
        "--no-headers",
    ).stdout.split()
    if ctx.owns_namespace and CRDS[0] in ctx.crds and owned(CRDS[0], DCS, ns):
        oc("-n", ns, "delete", CRDS[0], DCS, "--timeout=180s")


@task
def remove_installation(args, ctx):
    ns = args.namespace
    selector = f"{OWNER}={ns}"
    kinds = "clusterrolebindings,clusterroles,customresourcedefinitions"
    objects = oc("get", kinds, "-l", selector, "-o", "name").stdout.split()
    owns_namespace = owned("namespace", ns)
    if objects or owns_namespace:
        for crd in ctx.crds:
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
