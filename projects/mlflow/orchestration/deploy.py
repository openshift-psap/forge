"""Compose the MLflow stack from its component toolboxes."""

from projects.mlflow.toolbox.deploy_collector import main as deploy_collector
from projects.mlflow.toolbox.deploy_mlflow import main as deploy_mlflow
from projects.mlflow.toolbox.deploy_pg import main as deploy_pg
from projects.mlflow.toolbox.deploy_seaweedfs import main as deploy_seaweedfs
from projects.mlflow.toolbox.prepare_stack import main as prepare_stack


def deploy_stack(cfg, *, monitoring: bool) -> None:
    """Deploy PostgreSQL, SeaweedFS, Collector, and MLflow in order."""
    stack = prepare_stack.run(
        namespace=cfg.namespace,
        mode=cfg.mode,
        mlflow_image=cfg.images["mlflow"],
        upstream_ref=getattr(cfg, "upstream_ref", "master"),
        upstream_image=cfg.images.get("upstream_runtime", "python:3.12-slim"),
        replicas=cfg.replicas,
        workers=cfg.workers,
    )
    deploy_pg.run(
        namespace=cfg.namespace,
        storage_host=stack.storage_host,
        image=cfg.images["postgresql"],
        exporter_image=cfg.images["postgres_exporter"] if monitoring else "",
        storage_class=cfg.storage_class,
        shared_buffers=cfg.postgresql_shared_buffers,
        max_wal_size=cfg.postgresql_max_wal_size,
        max_connections=cfg.postgresql_max_connections,
        memory_request=cfg.postgresql_memory_request,
    )
    deploy_seaweedfs.run(
        namespace=cfg.namespace,
        applications=stack.applications,
        load_host=stack.load_host,
        image=cfg.images["seaweedfs"],
        aws_cli_image=cfg.images["aws_cli"],
        storage_class=cfg.storage_class,
    )
    deploy_collector.run(
        namespace=cfg.namespace,
        applications=stack.applications,
        load_host=stack.load_host,
        trace_endpoint=stack.backend.trace_endpoint,
        image=cfg.images["collector"],
        replicas=cfg.collector_replicas,
        batch_size=cfg.collector_batch_size,
        batch_timeout=cfg.collector_batch_timeout,
        queue_size=cfg.collector_queue_size,
        auth_enabled=stack.backend.auth_enabled,
        tls_enabled=stack.backend.metrics_tls,
    )
    deploy_mlflow.run(
        namespace=cfg.namespace,
        mode=stack.mode,
        applications=stack.applications,
        mlflow_workers=stack.mlflow_workers,
        replicas=cfg.replicas,
        workers=cfg.workers,
        mlflow_image=cfg.images["mlflow"],
        upstream_ref=getattr(cfg, "upstream_ref", "master"),
        upstream_image=cfg.images.get("upstream_runtime", "python:3.12-slim"),
    )
