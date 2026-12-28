"""Create a dedicated DCH installation using the upstream OpenShift overlay."""

import json
import re
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from projects.core.dsl import entrypoint, execute_tasks, shell, task
from projects.core.dsl.utils.k8s import oc
from projects.dch_perf.toolbox import CRDS, OWNER

SOURCE = "https://github.com/opendatahub-io/data-connect-hub.git"


@entrypoint
def run(*, namespace: str, source_commit: str):
    return execute_tasks(locals())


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
            [*git, "fetch", "--depth=1", SOURCE, args.source_commit],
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


@task
def provision_storage(args, ctx):
    """The namespace owns the disposable database claim and credentials."""
    claim = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "postgres"},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    }
    oc("-n", args.namespace, "create", "-f", "-", input_text=json.dumps(claim))
    password = secrets.token_urlsafe(32)
    url = f"postgresql://dch:{password}@postgres:5432/dch?sslmode=require"
    for name, data in (
        ("postgres", {"password": password, "instance": args.namespace}),
        ("dch-database-config", {"secret-config.toml": f'[database]\nurl = "{url}"\n'}),
    ):
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name},
            "stringData": data,
        }
        oc(
            "-n",
            args.namespace,
            "create",
            "-f",
            "-",
            input_text=json.dumps(secret),
            handled_secretly=True,
        )
