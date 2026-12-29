"""Create a dedicated DCH installation from the OpenShift overlay of a source repository."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from projects.core.dsl import entrypoint, execute_tasks, on_failure, shell, task
from projects.core.dsl.utils.k8s import oc
from projects.dch_perf.toolbox import CRDS, OWNER, capture_status


@entrypoint
def run(*, namespace: str, source_repo: str, source_commit: str):
    """Install the DCH controller from scratch into a namespace owned by this run.

    ./bin/run_toolbox dch_perf prepare_platform --namespace NS --source-repo URL --source-commit SHA

    Args:
        namespace: Run namespace to create. It labels every installed object.
        source_repo: Git URL of the DCH repository, upstream, midstream or downstream.
        source_commit: Full commit SHA to install from source_repo.
    """
    return execute_tasks(locals())


@on_failure(capture_status)
@task
def install_controller(args, ctx):
    """A pre-existing DCH API belongs to another installation. Never adopt it."""
    if not re.fullmatch("[0-9a-f]{40}", args.source_commit):
        raise ValueError("Pin the DCH source to a full commit SHA")
    if oc("get", "crd", *CRDS, "--ignore-not-found", "-o", "name").stdout.strip():
        raise RuntimeError("DCH is already installed. This preset needs a clean DCH target")

    with TemporaryDirectory() as directory:
        git = ["git", "-C", directory]
        shell.run([*git, "init", "-q"], shell=False)
        shell.run(
            [*git, "fetch", "--depth=1", args.source_repo, args.source_commit],
            shell=False,
            timeout_seconds=300,
        )
        shell.run([*git, "checkout", "--detach", args.source_commit], shell=False)
        overlay = {
            "resources": ["dc-controller/config/overlays/openshift"],
            "namespace": args.namespace,
            "labels": [{"pairs": {OWNER: args.namespace}}],
        }
        (Path(directory) / "kustomization.yaml").write_text(yaml.safe_dump(overlay))
        manifests = oc("kustomize", directory, log_stdout=False).stdout

    # Create fails on collisions, including cluster-wide RBAC. Never patch shared objects.
    # Kustomize sorts the Namespace first. Abort before creating anything in a
    # namespace owned by somebody else, even if the API reports AlreadyExists.
    namespace, _, remaining = manifests.partition("\n---\n")
    doc = yaml.safe_load(namespace)
    if doc["kind"] != "Namespace" or doc["metadata"]["name"] != args.namespace:
        raise ValueError("Expected the run namespace first in the DCH overlay")
    oc("create", "-f", "-", input_text=namespace)
    oc("create", "-f", "-", input_text=remaining)
    oc("wait", "--for=condition=Established", "crd", *CRDS, "--timeout=90s")
    oc(
        "-n",
        args.namespace,
        "rollout",
        "status",
        "deployment/dc-controller-manager",
        "--timeout=300s",
        timeout_seconds=320,
    )


if __name__ == "__main__":
    run.main()
