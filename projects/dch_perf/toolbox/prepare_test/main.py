"""Provision the disposable database storage that each DCH test starts from."""

import json
import secrets

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc
from projects.dch_perf.toolbox import DATABASE, DATABASE_CONFIG


@entrypoint
def run(*, namespace: str):
    """Create the database claim and credentials for one DCH test.

    ./bin/run_toolbox dch_perf prepare_test --namespace "$NAMESPACE"

    Args:
        namespace: Run namespace created by prepare_platform.
    """
    return execute_tasks(locals())


@task
def provision_storage(args, ctx):
    """The namespace owns the disposable database claim and credentials."""
    claim = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": DATABASE},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    }
    oc("-n", args.namespace, "create", "-f", "-", input_text=json.dumps(claim))
    password = secrets.token_urlsafe(32)
    url = f"postgresql://dch:{password}@{DATABASE}:5432/dch?sslmode=require"
    for name, data in (
        (DATABASE, {"password": password, "instance": args.namespace}),
        (DATABASE_CONFIG, {"secret-config.toml": f'[database]\nurl = "{url}"\n'}),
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


if __name__ == "__main__":
    run.main()
