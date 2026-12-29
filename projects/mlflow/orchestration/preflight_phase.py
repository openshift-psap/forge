"""Preflight checks for the standalone MLflow benchmark."""

from datetime import UTC, datetime

from projects.core.dsl.utils.k8s import oc_get_json
from projects.core.library import ci, config
from projects.mlflow.orchestration import cleanup_phase
from projects.mlflow.orchestration.deploy import deploy_stack
from projects.mlflow.toolbox.capture_test_logs import main as capture_test_logs
from projects.mlflow.toolbox.smoke_test import main as smoke_test_command


def run() -> int:
    """Require two Ready, schedulable workers for storage and the server."""
    nodes = oc_get_json("nodes", selector="node-role.kubernetes.io/worker")["items"]
    ready_workers = [
        node
        for node in nodes
        if any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in node.get("status", {}).get("conditions", [])
        )
        and not node.get("spec", {}).get("unschedulable", False)
        and not any(
            taint.get("effect") in ("NoSchedule", "NoExecute")
            for taint in node.get("spec", {}).get("taints", [])
        )
    ]
    if len(ready_workers) < 2:
        raise RuntimeError(
            "MLflow requires at least two Ready, schedulable worker nodes "
            f"(found {len(ready_workers)})"
        )
    return run_smoke_test()


@config.requires(
    monitoring="prom.capture.enabled",
    mode="platform.mode",
    namespace="platform.namespace",
    images="images",
    replicas="platform.replicas",
    workers="platform.workers",
    collector_replicas="platform.collector_replicas",
    collector_batch_size="platform.collector_batch_size",
    collector_batch_timeout="platform.collector_batch_timeout",
    collector_queue_size="platform.collector_queue_size",
    replay="test.replay",
    upstream_ref="platform.upstream_ref",
    storage_class="platform.storage_class",
    postgresql_shared_buffers="platform.postgresql_shared_buffers",
    postgresql_max_wal_size="platform.postgresql_max_wal_size",
    postgresql_max_connections="platform.postgresql_max_connections",
    postgresql_memory_request="platform.postgresql_memory_request",
)
def run_smoke_test(_cfg) -> int:
    """Deploy a disposable stack and run the existing trace write/read smoke test."""
    if oc_get_json("namespace", name=_cfg.namespace, ignore_not_found=True):
        raise RuntimeError(
            f"Preflight namespace {_cfg.namespace} already exists; refusing to adopt it."
        )

    start = datetime.now(UTC).isoformat()
    try:
        deploy_stack(_cfg, monitoring=_cfg.replay and _cfg.monitoring)
        smoke_test_command.run(
            mode=_cfg.mode,
            namespace=_cfg.namespace,
            upstream_ref=_cfg.upstream_ref,
            upstream_image=_cfg.images["upstream_runtime"],
        )
    finally:
        try:
            capture_test_logs.run(namespace=_cfg.namespace, mode=_cfg.mode, since_time=start)
        except Exception as error:
            ci.add_notification_file(
                "mlflow-preflight-log-capture",
                f"MLflow preflight log capture failed: {type(error).__name__}",
            )
        finally:
            cleanup_phase.run(_cfg.namespace)
    return 0
