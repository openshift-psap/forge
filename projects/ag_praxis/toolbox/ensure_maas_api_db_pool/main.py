from __future__ import annotations

import json
import logging

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")

MAAS_API_DEPLOYMENT = "maas-api"

# Go sql.DB pool knobs maas-api reads (internal/api_keys/db_driver.go,
# configureConnectionPool). Product defaults: 25 open / 5 idle conns.
DB_POOL_ENV_VARS = {
    "max_open_conns": "DB_MAX_OPEN_CONNS",
    "max_idle_conns": "DB_MAX_IDLE_CONNS",
}


@entrypoint
def run(
    *,
    infra_namespace: str = "redhat-ai-gateway-infra",
    max_open_conns: int | None = None,
    max_idle_conns: int | None = None,
):
    """Reconcile the maas-api DB connection pool (Go sql.DB) on the Deployment.

    The pool sizes are plain env vars on the maas-api Deployment
    (DB_MAX_OPEN_CONNS / DB_MAX_IDLE_CONNS; product defaults 25 open / 5
    idle). No CR exposes them -- the Deployment is rendered by maas-controller
    from the Config CR with a fixed env list -- so this is a live patch,
    re-enforced per endpoint by the orchestration: a maas-controller
    re-render can revert it, and the next reensure (or the verification
    failing the run at the next invocation) catches that.

    A change rolls the maas-api pods: the rollout is waited on, and the
    verification checks the RUNNING pod's env -- ground truth, the Deployment
    spec alone does not prove the new pool is serving. None restores the
    platform baseline (forge's env entries are removed); a no-op change
    patches nothing and rolls nothing.

    Args:
        infra_namespace: Namespace where maas-api runs.
        max_open_conns: DB_MAX_OPEN_CONNS, or None for the platform default.
        max_idle_conns: DB_MAX_IDLE_CONNS, or None for the platform default.
    """
    return execute_tasks(locals())


def _env_index(env: list, name: str) -> int | None:
    """Index of the env entry with this name on container 0, else None."""
    return next((i for i, entry in enumerate(env) if entry.get("name") == name), None)


def build_db_pool_patch(env: list, desired: dict) -> tuple[list, list]:
    """JSON-patch ops reconciling the DB pool env vars, and change descriptions.

    `desired` maps env-var name to the wanted int value, or None to remove.
    Ops are ordered replace, then append, then remove-descending: appends do
    not shift existing indices, and descending removals stay valid as earlier
    removals shorten the list.
    """
    replaces, adds, removes = [], [], []
    changes = []
    for key, value in desired.items():
        index = _env_index(env, key)
        if value is None:
            if index is not None:
                removes.append(
                    {"op": "remove", "path": f"/spec/template/spec/containers/0/env/{index}"}
                )
                changes.append(f"removed {key}")
        elif index is None:
            adds.append(
                {
                    "op": "add",
                    "path": "/spec/template/spec/containers/0/env/-",
                    "value": {"name": key, "value": str(value)},
                }
            )
            changes.append(f"set {key}={value}")
        elif env[index].get("value") != str(value):
            replaces.append(
                {
                    "op": "replace",
                    "path": f"/spec/template/spec/containers/0/env/{index}/value",
                    "value": str(value),
                }
            )
            changes.append(f"set {key}={value} (was {env[index].get('value')})")

    removes.sort(key=lambda op: op["path"], reverse=True)
    return replaces + adds + removes, changes


@task
def reconcile_db_pool_env(args, ctx):
    """Set, replace or remove the DB pool env vars on the maas-api Deployment.

    Idempotent: when the live env already matches the desired values, nothing
    is patched and no rollout is triggered -- every benchmark endpoint runs
    this, and maas-api must not roll when the config did not change.
    """
    ctx.db_pool_patched = False

    deployment = oc_get_json("deployment", name=MAAS_API_DEPLOYMENT, namespace=args.infra_namespace)
    containers = (
        deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    )
    if not containers:
        raise RuntimeError(
            f"Deployment {MAAS_API_DEPLOYMENT} in {args.infra_namespace} has no containers"
        )
    env = containers[0].get("env") or []

    desired = {
        DB_POOL_ENV_VARS["max_open_conns"]: args.max_open_conns,
        DB_POOL_ENV_VARS["max_idle_conns"]: args.max_idle_conns,
    }
    ops, changes = build_db_pool_patch(env, desired)
    if not ops:
        return f"maas-api DB pool already as configured: {desired}"

    oc(
        "patch",
        "deployment",
        MAAS_API_DEPLOYMENT,
        "-n",
        args.infra_namespace,
        "--type",
        "json",
        "-p",
        json.dumps(ops),
    )
    ctx.db_pool_patched = True
    return f"Patched maas-api DB pool: {'; '.join(changes)}"


@retry(attempts=10, delay=10, backoff=1.0)
@task
def wait_maas_api_rollout(args, ctx):
    """Wait for the maas-api rollout the DB pool patch triggered."""
    if not ctx.db_pool_patched:
        return "Skipped: no DB pool change, no rollout"

    result = oc(
        "rollout",
        "status",
        f"deployment/{MAAS_API_DEPLOYMENT}",
        "-n",
        args.infra_namespace,
        "--timeout=300s",
        check=False,
    )
    if result.returncode != 0:
        return False, f"maas-api rollout not finished: {result.stderr.strip()}"

    return "maas-api rollout complete"


@retry(attempts=30, delay=10, backoff=1.0)
@task
def verify_db_pool(args, ctx):
    """Verify the RUNNING maas-api pod carries the desired pool settings.

    Ground truth is the pod's container env, not the Deployment spec: the
    rollout proves the new ReplicaSet is live, but a mid-flight maas-api
    replacement (or a reverted patch rolled again by the controller) must
    surface as a mismatch, not as a silently unconfigured pool.
    """
    deployment = oc_get_json("deployment", name=MAAS_API_DEPLOYMENT, namespace=args.infra_namespace)
    match_labels = deployment.get("spec", {}).get("selector", {}).get("matchLabels") or {}
    selector = ",".join(f"{k}={v}" for k, v in match_labels.items())
    if not selector:
        raise RuntimeError(f"Deployment {MAAS_API_DEPLOYMENT} has no pod selector")

    pods = oc_get_json("pod", namespace=args.infra_namespace, selector=selector)
    running = [
        pod
        for pod in (pods or {}).get("items") or []
        if pod.get("status", {}).get("phase") == "Running"
    ]
    if not running:
        return False, f"No running {MAAS_API_DEPLOYMENT} pod in {args.infra_namespace}"

    desired = {
        DB_POOL_ENV_VARS["max_open_conns"]: args.max_open_conns,
        DB_POOL_ENV_VARS["max_idle_conns"]: args.max_idle_conns,
    }
    problems = []
    for pod in running:
        name = pod["metadata"]["name"]
        env = {
            entry.get("name"): entry.get("value")
            for container in pod.get("spec", {}).get("containers", [])
            for entry in container.get("env") or []
        }
        for key, value in desired.items():
            expected = str(value) if value is not None else None
            if env.get(key) != expected:
                problems.append(f"{name}: {key}={env.get(key)!r}, expected {expected!r}")

    if problems:
        return False, "; ".join(problems)

    return f"maas-api DB pool in effect ({desired}) on {len(running)} running pod(s)"


if __name__ == "__main__":
    run.main()
