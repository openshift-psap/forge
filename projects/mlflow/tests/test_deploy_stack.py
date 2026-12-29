from types import SimpleNamespace
from unittest.mock import Mock

from projects.mlflow.orchestration import deploy


def test_deploy_stack_composes_component_toolboxes(monkeypatch):
    backend = SimpleNamespace(
        trace_endpoint="https://mlflow.apps.svc/v1/traces",
        auth_enabled=True,
        metrics_tls=True,
    )
    stack = SimpleNamespace(
        storage_host="pg-host",
        load_host="load-host",
        applications="apps",
        mode="standalone",
        mlflow_workers={"mlflow-host": "mlflow-node"},
        backend=backend,
    )
    prepare_run = Mock(return_value=stack)
    pg_run = Mock()
    seaweedfs_run = Mock()
    collector_run = Mock()
    mlflow_run = Mock()
    monkeypatch.setattr(deploy.prepare_stack, "run", prepare_run)
    monkeypatch.setattr(deploy.deploy_pg, "run", pg_run)
    monkeypatch.setattr(deploy.deploy_seaweedfs, "run", seaweedfs_run)
    monkeypatch.setattr(deploy.deploy_collector, "run", collector_run)
    monkeypatch.setattr(deploy.deploy_mlflow, "run", mlflow_run)
    cfg = SimpleNamespace(
        namespace="bench",
        mode="standalone",
        replicas=2,
        workers=8,
        storage_class="fast-ssd",
        collector_replicas=3,
        collector_batch_size=64,
        collector_batch_timeout="2s",
        collector_queue_size=2500,
        upstream_ref="a" * 40,
        postgresql_shared_buffers="256MB",
        postgresql_max_wal_size="2GB",
        postgresql_max_connections=200,
        postgresql_memory_request="4Gi",
        images={
            "mlflow": "mlflow:test",
            "postgresql": "pg:test",
            "postgres_exporter": "exporter:test",
            "seaweedfs": "s3:test",
            "aws_cli": "aws:test",
            "collector": "collector:test",
            "upstream_runtime": "python:test",
        },
    )

    deploy.deploy_stack(cfg, monitoring=True)

    prepare_run.assert_called_once_with(
        namespace="bench",
        mode="standalone",
        mlflow_image="mlflow:test",
        upstream_ref="a" * 40,
        upstream_image="python:test",
        replicas=2,
        workers=8,
    )
    pg_run.assert_called_once_with(
        namespace="bench",
        storage_host="pg-host",
        image="pg:test",
        exporter_image="exporter:test",
        storage_class="fast-ssd",
        shared_buffers="256MB",
        max_wal_size="2GB",
        max_connections=200,
        memory_request="4Gi",
    )
    seaweedfs_run.assert_called_once_with(
        namespace="bench",
        applications="apps",
        load_host="load-host",
        image="s3:test",
        aws_cli_image="aws:test",
        storage_class="fast-ssd",
    )
    collector_run.assert_called_once_with(
        namespace="bench",
        applications="apps",
        load_host="load-host",
        trace_endpoint="https://mlflow.apps.svc/v1/traces",
        image="collector:test",
        replicas=3,
        batch_size=64,
        batch_timeout="2s",
        queue_size=2500,
        auth_enabled=True,
        tls_enabled=True,
    )
    mlflow_run.assert_called_once_with(
        namespace="bench",
        mode="standalone",
        applications="apps",
        mlflow_workers={"mlflow-host": "mlflow-node"},
        replicas=2,
        workers=8,
        mlflow_image="mlflow:test",
        upstream_ref="a" * 40,
        upstream_image="python:test",
    )
