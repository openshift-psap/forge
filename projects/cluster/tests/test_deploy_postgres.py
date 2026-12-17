"""PostgreSQL startup observations and create-only provisioning on a local API fixture."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.cluster.toolbox.deploy_postgres import main as pg


@pytest.fixture
def server(monkeypatch):
    args = SimpleNamespace(namespace="lab", pvc="history")
    deployment = {
        "kind": "Deployment",
        "metadata": {"name": "postgres", "namespace": "lab", "uid": "db"},
    }
    rs = {
        "metadata": {
            "uid": "rs1",
            "ownerReferences": [{"controller": True, "uid": "db", "kind": "Deployment"}],
        }
    }
    container = {
        "name": "postgres",
        "restartCount": 0,
        "ready": False,
        "state": {"waiting": {"reason": "ContainerCreating"}},
    }
    pod = {
        "metadata": {
            "name": "postgres-rs1-x",
            "uid": "pod1",
            "ownerReferences": [{"controller": True, "uid": "rs1", "kind": "ReplicaSet"}],
        },
        "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "history"}}]},
        "status": {
            "phase": "Pending",
            "conditions": [
                {
                    "type": "PodScheduled",
                    "status": "False",
                    "reason": "Unschedulable",
                    "message": "volume node affinity conflict",
                }
            ],
            "containerStatuses": [container],
        },
    }
    objects = {"Deployment": deployment, "replicasets": {"items": [rs]}, "pods": {"items": [pod]}}
    monkeypatch.setattr(pg, "oc_get_json", lambda kind, **_: objects[kind])
    return (
        args,
        SimpleNamespace(deployment_uid="db", deployment=deployment, running_uid="pod1"),
        pod,
        container,
        objects,
    )


def test_two_startup_stages_report_reason_then_pass(server):
    args, ctx, pod, c, _ = server
    running = pg.wait_postgres_running.__wrapped__
    ready = pg.wait_postgres_ready.__wrapped__
    ok, detail = running(args, ctx)
    assert ok is False and "volume node affinity conflict" in detail
    c["state"] = {"waiting": {"reason": "ImagePullBackOff"}}
    assert "ImagePullBackOff" in running(args, ctx)[1]
    c["state"] = {"running": {}}
    pod["status"].update(phase="Running", conditions=[])
    assert isinstance(running(args, ctx), str)
    assert ready(args, ctx)[0] is False
    c["ready"] = True
    pod["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
    assert "1/1 Ready" in ready(args, ctx)


@pytest.mark.parametrize("stage", ["wait_postgres_running", "wait_postgres_ready"])
@pytest.mark.parametrize("group", ["initContainerStatuses", "containerStatuses"])
def test_restart_is_terminal_even_when_ready(server, stage, group):
    args, ctx, pod, c, _ = server
    c.update(ready=True, state={"running": {}})
    pod["status"].update(phase="Running", conditions=[{"type": "Ready", "status": "True"}])
    pod["status"].setdefault(group, [{"name": "prepare-server-key"}])[0]["restartCount"] = 1
    with pytest.raises(RuntimeError, match="restarted"):
        getattr(pg, stage).__wrapped__(args, ctx)


def test_foreign_replica_set_is_never_accepted(server):
    args, ctx, _, _, objects = server
    objects["replicasets"]["items"][0]["metadata"]["ownerReferences"][0]["uid"] = (
        "another-deployment"
    )
    with pytest.raises(ValueError, match="use reuse"):
        pg.check_consumers(args.namespace, args.pvc, ctx.deployment)
    assert pg.wait_postgres_running.__wrapped__(args, ctx)[0] is False


def test_refuses_pod_replaced_between_stages(server):
    args, ctx, pod, c, _ = server
    c.update(ready=True, state={"running": {}})
    pod["status"].update(phase="Running", conditions=[{"type": "Ready", "status": "True"}])
    pg.wait_postgres_running.__wrapped__(args, ctx)
    pod["metadata"]["uid"] = "replacement"
    with pytest.raises(RuntimeError, match="replaced"):
        pg.wait_postgres_ready.__wrapped__(args, ctx)


@pytest.mark.parametrize(
    "task,attempts", [(pg.wait_postgres_running, 13), (pg.wait_postgres_ready, 61)]
)
def test_wait_exhaustion_exposes_last_reason(server, monkeypatch, task, attempts):
    import time

    from projects.core.dsl.task import RetryFailure, _execute_with_retry

    monkeypatch.setattr(time, "sleep", lambda _: None)
    args, ctx, *_ = server
    assert task._retry_config["attempts"] == attempts
    with pytest.raises(RetryFailure, match="volume node affinity conflict"):
        _execute_with_retry(task.__wrapped__, attempts, 5, 1, False, args, ctx)


def test_rechecks_consumers_before_deployment_creation(server, monkeypatch):
    args, ctx, pod, _, _ = server
    pod["metadata"]["ownerReferences"] = []
    create = Mock()
    monkeypatch.setattr(pg, "oc", create)
    with pytest.raises(ValueError, match="use reuse"):
        pg.prepare_deployment.__wrapped__(args, ctx)
    create.assert_not_called()


def test_render_for_another_application():
    svc, ca, deployment = pg.render(
        namespace="other",
        image="example.com/pg:18",
        pvc="history",
        credential_secret_name="db-credential",
        ca_configmap="ca",
        username="loadtest",
        database="runs",
    )
    spec = deployment["spec"]["template"]["spec"]
    assert [svc["kind"], ca["kind"], deployment["kind"]] == ["Service", "ConfigMap", "Deployment"]
    assert (
        deployment["spec"]["strategy"] == {"type": "Recreate"}
        and deployment["spec"]["replicas"] == 1
    )
    assert "nodeSelector" not in spec
    assert spec["volumes"][0]["persistentVolumeClaim"]["claimName"] == "history"
    env = {v["name"]: v for v in spec["containers"][0]["env"]}
    assert (
        env["POSTGRESQL_DATABASE"]["value"] == "runs"
        and env["POSTGRESQL_USER"]["value"] == "loadtest"
    )
    assert env["POSTGRESQL_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "db-credential",
        "key": "password",
    }
    init_env = {v["name"]: v for v in spec["initContainers"][0]["env"]}
    assert init_env["FORGE_DB_INSTANCE"]["valueFrom"]["secretKeyRef"] == {
        "name": "db-credential",
        "key": "instance",
    }
    server = spec["containers"][0]
    assert server["resources"] == {"requests": {"cpu": "1", "memory": "1Gi"}}
    port = svc["spec"]["ports"][0]
    assert port["port"] == port["targetPort"] == pg.POSTGRES_PORT == 5432
    assert server["ports"][0]["containerPort"] == pg.POSTGRES_PORT
    probe = server["readinessProbe"]["exec"]["command"]
    assert probe[probe.index("-p") + 1] == str(pg.POSTGRES_PORT)
