"""Run a fresh MLflow stack and agent replay per matrix cell."""

import json
import logging
from datetime import UTC, datetime, timedelta

from projects.cluster.library.prom.collection import (
    capture_prometheus,
    prepare_user_workload_monitoring,
)
from projects.core.dsl.utils.k8s import oc_get_json
from projects.core.library import ci, config, env, postprocess
from projects.core.library.matrix import activate_combination, compute_matrix
from projects.mlflow.orchestration import cleanup_phase
from projects.mlflow.toolbox.apply_infra import main as apply_infra_command
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.capture_postgresql_stats import run as capture_postgresql_stats
from projects.mlflow.toolbox.capture_test_logs import main as capture_test_logs
from projects.mlflow.toolbox.run_k6_workload import main as workload

logger = logging.getLogger(__name__)


@config.requires(
    matrix="test.matrix_benchmarking", replay="test.replay", monitoring="prom.capture.enabled"
)
def run_matrix(_cfg):
    if not _cfg.replay:
        return run_current()
    dimensions = _cfg.matrix.get("dimensions", {})
    for key, values in dimensions.items():
        if key not in ("test.agents", "test.source", "platform.workers", "platform.replicas"):
            raise ValueError(f"Unknown MLflow dimension: {key}")
        if not isinstance(values, list) or not values:
            raise ValueError(f"{key} requires a nonempty list")
        if key == "test.source":
            valid_values = all(isinstance(value, str) and value for value in values)
            expected = "nonempty strings"
        else:
            valid_values = all(type(value) is int and value >= 1 for value in values)
            expected = "positive integers"
        if not valid_values:
            raise ValueError(f"{key} requires a nonempty list of {expected}")
    if _cfg.monitoring:
        prepare_user_workload_monitoring(during="test")
    return postprocess.run_and_postprocess(run_cells, compute_matrix(_cfg.matrix))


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
    agents="test.agents",
    source="test.source",
    replay="test.replay",
    cache="test.cache",
    upstream_ref="platform.upstream_ref",
    storage_class="platform.storage_class",
)
def run_current(_cfg):
    if not _cfg.replay:
        return run(_cfg)
    source = getattr(_cfg, "source", None) or "exgentic"
    labels = {key: getattr(_cfg, key) for key in ("mode", "agents", "replicas", "workers")}
    labels["source"] = source
    labels["storage_class"] = _cfg.storage_class or "default"
    name = "mlflow-replay_{mode}_agents-{agents}_replicas-{replicas}_workers-{workers}".format(
        **labels
    )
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
            capture_postgresql_stats(namespace=cfg.namespace, action="reset")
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
    )


def run_replay(cfg, monitoring):
    completed = False
    pending_failure = False
    try:
        workload.run(
            namespace=cfg.namespace,
            agents=cfg.agents,
            source=getattr(cfg, "source", None) or "exgentic",
            k6_image=cfg.images["k6"],
            cache=cfg.cache,
            monitoring=monitoring,
        )
        completed = True
    except BaseException:
        pending_failure = True
        raise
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
        try:
            capture_postgresql_stats(namespace=cfg.namespace, action="capture")
        except Exception as error:
            ci.add_notification_file(
                "mlflow-postgresql-stats",
                f"PostgreSQL diagnostic capture failed: {type(error).__name__}",
            )
            if not pending_failure:
                raise


def capture_replay(cfg, *, allow_missing=False):
    windows = list(env.ARTIFACT_DIR.glob("*run_k6_workload/replay-start.txt"))
    if allow_missing and not windows:
        return  # Workload setup failed before the first sample.
    if len(windows) != 1:
        raise RuntimeError(f"Expected one replay start time, found {len(windows)}")
    window = windows[0]
    start = datetime.fromisoformat(window.read_text())
    end = datetime.now(UTC)
    result = window.with_name("metrics.json")
    if result.exists():
        end = start + timedelta(seconds=json.loads(result.read_text())["elapsed_seconds"])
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
                "replay_seconds": max(1, int((end - start).total_seconds())),
                "replay_end": int(end.timestamp()),
                "applications": backend_for_mode(cfg.mode, cfg.namespace).applications_namespace,
            },
        )
