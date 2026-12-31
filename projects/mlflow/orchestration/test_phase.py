"""Run a fresh MLflow stack and agent replay per matrix cell."""

import logging
import re
from datetime import UTC, datetime, timedelta

from projects.cluster.library.prom.collection import (
    capture_prometheus,
    prepare_user_workload_monitoring,
)
from projects.core.dsl.utils.k8s import oc_get_json
from projects.core.library import ci, config, env, postprocess
from projects.core.library.matrix import PRESETS_DIMENSION, activate_combination, compute_matrix
from projects.mlflow.orchestration import cleanup_phase
from projects.mlflow.toolbox.apply_infra import main as apply_infra_command
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.capture_test_logs import main as capture_test_logs
from projects.mlflow.toolbox.run_k6_workload import main as workload

logger = logging.getLogger(__name__)


@config.requires(
    matrix="test.matrix_benchmarking",
    replay="test.replay",
    monitoring="prom.capture.enabled",
    agent_counts="test.agent_counts",
)
def run_matrix(_cfg):
    if not _cfg.replay:
        return run_current()
    dimensions = dict(_cfg.matrix.get("dimensions", {}))
    if _cfg.agent_counts:
        if isinstance(_cfg.agent_counts, str):
            raw_counts = [value.strip() for value in _cfg.agent_counts.split(",") if value.strip()]
        elif isinstance(_cfg.agent_counts, (list, tuple)):
            raw_counts = list(_cfg.agent_counts)
        else:
            raise ValueError("test.agent_counts must be a comma-separated string or a list")
        try:
            agent_counts = [int(value) for value in raw_counts]
        except (TypeError, ValueError) as error:
            raise ValueError("test.agent_counts must contain only integers") from error
        if not agent_counts or any(value < 1 for value in agent_counts):
            raise ValueError("test.agent_counts must contain positive integers")
        dimensions["test.agents"] = list(dict.fromkeys(agent_counts))
    integer_dimensions = {
        "test.agents",
        "platform.workers",
        "platform.replicas",
        "platform.collector_replicas",
        "platform.collector_batch_size",
        "platform.collector_queue_size",
    }
    string_dimensions = {
        "test.source",
        "platform.collector_batch_timeout",
        "platform.upstream_ref",
    }
    for key, values in dimensions.items():
        if key == PRESETS_DIMENSION:
            if not isinstance(values, list) or not values:
                raise ValueError(f"{key} requires a nonempty list")
            continue
        if key not in integer_dimensions | string_dimensions:
            raise ValueError(f"Unknown MLflow dimension: {key}")
        if not isinstance(values, list) or not values:
            raise ValueError(f"{key} requires a nonempty list")
        if key in string_dimensions:
            valid_values = all(isinstance(value, str) and value.strip() for value in values)
            expected = "nonempty strings"
            if key == "platform.upstream_ref":
                valid_values = valid_values and all(
                    value == "master" or re.fullmatch(r"[0-9a-f]{40}", value) for value in values
                )
                expected = "full commit SHAs or master"
        else:
            valid_values = all(type(value) is int and value >= 1 for value in values)
            expected = "positive integers"
        if not valid_values:
            raise ValueError(f"{key} requires a nonempty list of {expected}")
    if _cfg.monitoring:
        prepare_user_workload_monitoring(during="test")
    return postprocess.run_and_postprocess(
        run_cells, compute_matrix({**_cfg.matrix, "dimensions": dimensions})
    )


def run_cells(combinations):
    for cell in combinations:
        with activate_combination(cell):
            run_current()
    return 0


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
    agents="test.agents",
    source="test.source",
    replay="test.replay",
    cache="test.cache",
    upstream_ref="platform.upstream_ref",
    storage_class="platform.storage_class",
    postgresql_shared_buffers="platform.postgresql_shared_buffers",
    postgresql_max_wal_size="platform.postgresql_max_wal_size",
    postgresql_max_connections="platform.postgresql_max_connections",
    postgresql_memory_request="platform.postgresql_memory_request",
)
def run_current(_cfg):
    if not _cfg.replay:
        return run(_cfg)
    source = getattr(_cfg, "source", None) or "exgentic"
    labels = {
        key: getattr(_cfg, key)
        for key in (
            "mode",
            "agents",
            "replicas",
            "workers",
            "collector_replicas",
            "collector_batch_size",
            "collector_batch_timeout",
            "collector_queue_size",
            "upstream_ref",
        )
    }
    labels["source"] = source
    labels["storage_class"] = _cfg.storage_class or "default"
    labels["postgresql_shared_buffers"] = _cfg.postgresql_shared_buffers
    labels["postgresql_max_wal_size"] = _cfg.postgresql_max_wal_size
    labels["postgresql_max_connections"] = _cfg.postgresql_max_connections
    labels["postgresql_memory_request"] = _cfg.postgresql_memory_request or "none"
    name = "mlflow-replay_{mode}_agents-{agents}_replicas-{replicas}_workers-{workers}".format(
        **labels
    )
    if _cfg.mode == "upstream":
        name += f"_ref-{_cfg.upstream_ref[:8]}"
    if source != "exgentic":
        name += f"_source-{source}"
    with env.NextArtifactDir(name):
        directory = env.ARTIFACT_DIR
        postprocess.create_test_metadata(directory, labels)
        try:
            run(_cfg)
        except Exception as error:
            postprocess.update_test_labels_with_status(directory, False, type(error).__name__)
            raise
        postprocess.update_test_labels_with_status(directory, True, "Replay complete")
    return 0


def run(cfg):
    if oc_get_json("namespace", name=cfg.namespace, ignore_not_found=True):
        raise RuntimeError(
            f"Test namespace {cfg.namespace} already exists. Use a fresh namespace or run pre-cleanup first."
        )
    monitoring = cfg.replay and cfg.monitoring
    start = datetime.now(UTC).isoformat()
    try:
        _apply_infra(cfg, monitoring=monitoring)
        if cfg.replay:
            run_replay(cfg, monitoring)
        return 0
    finally:
        try:
            capture_test_logs.run(namespace=cfg.namespace, mode=cfg.mode, since_time=start)
        except Exception as error:
            ci.add_notification_file(
                "mlflow-log-capture", f"MLflow log capture failed: {type(error).__name__}"
            )
        finally:
            cleanup_phase.run(cfg.namespace)


def _apply_infra(cfg, *, monitoring: bool) -> None:
    """Deploy the configured MLflow server and supporting services."""
    apply_infra_command.run(
        namespace=cfg.namespace,
        replicas=cfg.replicas,
        workers=cfg.workers,
        collector_replicas=cfg.collector_replicas,
        collector_batch_size=cfg.collector_batch_size,
        collector_batch_timeout=cfg.collector_batch_timeout,
        collector_queue_size=cfg.collector_queue_size,
        collector_image=cfg.images["collector"],
        mlflow_image=cfg.images["mlflow"],
        postgres_exporter_image=cfg.images["postgres_exporter"] if monitoring else "",
        postgresql_image=cfg.images["postgresql"],
        seaweedfs_image=cfg.images["seaweedfs"],
        aws_cli_image=cfg.images["aws_cli"],
        mode=cfg.mode,
        upstream_ref=getattr(cfg, "upstream_ref", "master"),
        upstream_image=cfg.images.get("upstream_runtime", "python:3.12-slim"),
        storage_class=cfg.storage_class,
        postgresql_shared_buffers=cfg.postgresql_shared_buffers,
        postgresql_max_wal_size=cfg.postgresql_max_wal_size,
        postgresql_max_connections=cfg.postgresql_max_connections,
        postgresql_memory_request=cfg.postgresql_memory_request,
    )


def run_replay(cfg, monitoring):
    completed = False
    try:
        workload.run(
            namespace=cfg.namespace,
            agents=cfg.agents,
            source=getattr(cfg, "source", None) or "exgentic",
            k6_image=cfg.images["k6"],
            cache=cfg.cache,
            monitoring=monitoring,
            postgresql_diagnostics=True,
        )
        completed = True
    finally:
        if monitoring:
            try:
                capture_replay(cfg, allow_missing=not completed)
            except Exception as error:
                logger.exception(
                    "Prometheus capture failed for agents=%s; continuing the matrix",
                    cfg.agents,
                )
                ci.add_notification_file(
                    "mlflow-prometheus",
                    f"Prometheus capture failed for agents={cfg.agents}: "
                    f"{type(error).__name__}. See the cell's prometheus_metrics task log. "
                    "The replay result is retained and the matrix will continue.",
                )


def capture_replay(cfg, *, allow_missing=False):
    windows = list(env.ARTIFACT_DIR.glob("*run_k6_workload/replay-start.txt"))
    if allow_missing and not windows:
        return  # Workload setup failed before the first sample.
    if len(windows) != 1:
        raise RuntimeError(f"Expected one replay start time, found {len(windows)}")
    window = windows[0]
    start = datetime.fromisoformat(window.read_text())
    end = datetime.now(UTC)
    end_path = window.with_name("replay-end.txt")
    if end_path.exists():
        end = datetime.fromisoformat(end_path.read_text())
    elif not allow_missing:
        raise FileNotFoundError("Missing replay end timestamp")
    # The shared kube-burner toolbox accepts whole Unix seconds.
    if start.microsecond:
        start = start.replace(microsecond=0) + timedelta(seconds=1)
    end = end.replace(microsecond=0)
    with env.NextArtifactDir("prometheus_metrics"):
        capture_prometheus(
            start,
            end,
            {
                "namespace": cfg.namespace,
                "applications": backend_for_mode(cfg.mode, cfg.namespace).applications_namespace,
            },
        )
